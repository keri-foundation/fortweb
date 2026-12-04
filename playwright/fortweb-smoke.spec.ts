import { chromium, expect, test, type BrowserContext, type Page } from '@playwright/test';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';

const applicationOrigin = new URL(process.env['FORTWEB_BASE_URL'] ?? '').origin;
const rejectedExternalRequests = new WeakMap<BrowserContext, string[]>();

async function restrictToApplicationOrigin(context: BrowserContext) {
    const rejected: string[] = [];
    rejectedExternalRequests.set(context, rejected);
    await context.route('**/*', async (route) => {
        const url = new URL(route.request().url());
        if ((url.protocol === 'http:' || url.protocol === 'https:') && url.origin !== applicationOrigin) {
            rejected.push(url.href);
            await route.abort('blockedbyclient');
            return;
        }
        await route.continue();
    });
}

test.beforeEach(async ({ context }) => restrictToApplicationOrigin(context));

test.afterEach(async ({ context }) => {
    const rejected = rejectedExternalRequests.get(context) ?? [];
    try {
        expect(rejected).toEqual([]);
        console.log('application-network-guard external=0');
    } finally {
        await context.unroute('**/*');
        rejectedExternalRequests.delete(context);
    }
});

function isKnownRuntimeNoise(text: string): boolean {
    return (
        text.includes('SyntaxWarning: invalid escape sequence') ||
        /^\/lib\/python3\.14\/site-packages\/hio\/help\/doming\.py:(364|634): SyntaxWarning:/.test(text) ||
        text === '  _update(\\*pa, \\*\\*kwa): update attributes using dict like update syntax' ||
        text.startsWith("/lib/python3.14/site-packages/keri/core/parsing.py:651: SyntaxWarning: 'break' in a 'finally' block") ||
        text === '  break' ||
        text.includes("b'(?P<kind2>") ||
        text.includes('MapDom is a subclass of IceMapDom') ||
        text.includes('RawDom is subclass of MapDom')
    );
}

function collectUnexpectedPageErrors(page: Page): string[] {
    const pageErrors: string[] = [];
    page.on('pageerror', (error) => {
        pageErrors.push(error.message);
    });
    return pageErrors;
}

function collectUnexpectedConsoleErrors(page: Page): string[] {
    const consoleErrors: string[] = [];
    page.on('console', (message) => {
        if (message.type() !== 'error') {
            return;
        }

        const text = message.text();
        if (text.includes('favicon.ico')) {
            return;
        }
        if (isKnownRuntimeNoise(text)) {
            return;
        }

        consoleErrors.push(text);
    });
    return consoleErrors;
}

async function expectNoUnexpectedErrors(page: Page, pageErrors: string[], consoleErrors: string[]): Promise<void> {
    await page.waitForTimeout(250);
    expect(pageErrors).toEqual([]);
    expect(consoleErrors).toEqual([]);
}

test.describe('FortWeb smoke', () => {
    test('app boot renders the vault landing page', async ({ page }) => {
        test.setTimeout(300_000);
        const pageErrors = collectUnexpectedPageErrors(page);
        const consoleErrors = collectUnexpectedConsoleErrors(page);
        const nativeMessages: Array<{ type?: string; message?: string }> = [];
        await page.addInitScript(() => {
            const messages: Array<{ type?: string; message?: string }> = [];
            Object.defineProperty(window, '__fortwebNativeMessages', {
                configurable: false,
                value: messages,
                writable: false,
            });
            window.webkit = {
                messageHandlers: {
                    bridge: {
                        postMessage(payload: { type?: string; message?: string }) {
                            messages.push(structuredClone(payload));
                        },
                    },
                },
            };
        });

        const runtimeConfig = await page.request.get('/fortweb/pyscript-ci.toml');
        expect(runtimeConfig.status()).toBe(200);
        expect(await runtimeConfig.text()).toMatch(/^sha256\s*=\s*"[0-9a-f]{64}"$/m);

        await page.goto('/fortweb/app/index.html');

        await expect(page.locator('#app-root')).toBeAttached();
        await expect(page.locator('.topbar__brand-link')).toBeVisible();
        await expect(page.locator('.topbar__title')).toHaveText('FortWeb');
        await expect(page.getByRole('heading', { name: 'FortWeb', exact: true })).toBeAttached();
        await expect(page.locator('.home-splash')).toBeVisible();
        await expect(page.locator('.shell-tabbar')).toHaveCount(0);
        await expect(page.getByText('Browser Wallet')).toHaveCount(0);
        await expect(page.getByText('Create your first vault to begin using the mobile wallet.')).toHaveCount(0);
        await expect(page.getByRole('heading', { name: 'Your Vaults' })).toHaveCount(0);
        await expect(page).toHaveTitle(/FortWeb \| FortWeb/);

        await page.waitForFunction(() => (
            (window as typeof window & { __fortwebNativeMessages?: Array<{ message?: string }> })
                .__fortwebNativeMessages?.some(({ message }) => message?.includes('event=worker_preload_complete'))
        ));
        await page.getByRole('button', { name: 'Vaults' }).click();
        await page.getByText('Initialize New Vault').click();
        const vaultName = `locked-settings-${Date.now()}`;
        await page.locator('[data-create-vault-form] input[name="name"]').fill(vaultName);
        await page.locator('[data-dialog-submit]').click();
        await expect(page.getByRole('heading', { name: `Open ${vaultName}` })).toBeVisible();
        const unlockHash = await page.evaluate(() => window.location.hash);
        const vaultId = decodeURIComponent(unlockHash.match(/^#\/vaults\/([^/]+)\/unlock$/)?.[1] ?? '');
        expect(vaultId).toBeTruthy();
        await page.getByRole('button', { name: 'Open', exact: true }).click();
        await expect(page.getByRole('heading', { name: 'Local Identifiers', exact: true })).toBeVisible();
        await page.getByRole('button', { name: 'Lock vault' }).click();
        await expect(page.getByRole('heading', { name: `Open ${vaultName}` })).toBeVisible();

        await page.getByRole('button', { name: 'Vaults', exact: true }).click();
        const drawer = page.getByRole('dialog', { name: 'Vault switcher' });
        await drawer.getByRole('button', { name: 'Initialize New Vault' }).click();
        await expect(page.locator('[data-create-vault-form]')).toBeVisible();
        await page.getByRole('button', { name: 'Cancel', exact: true }).click();
        await page.getByRole('button', { name: 'Vaults', exact: true }).click();
        await drawer.getByRole('button', { name: new RegExp(vaultName) }).click();
        await expect(drawer).not.toBeVisible();
        await expect(page.getByRole('heading', { name: `Open ${vaultName}` })).toBeVisible();

        await page.evaluate(() => {
            const scope = window as typeof window & { __fortwebNativeMessages?: Array<{ type?: string; message?: string }> };
            scope.__fortwebNativeMessages?.splice(0);
        });
        await page.evaluate((lockedVaultId) => {
            window.location.hash = `#/vaults/${encodeURIComponent(lockedVaultId)}/settings`;
        }, vaultId);
        await expect(page).toHaveURL(new RegExp(`#\/vaults\/${encodeURIComponent(vaultId)}\/unlock$`));
        await expect(page.getByRole('heading', { name: `Open ${vaultName}` })).toBeVisible();
        nativeMessages.push(...await page.evaluate(() => (
            (window as typeof window & { __fortwebNativeMessages?: Array<{ type?: string; message?: string }> })
                .__fortwebNativeMessages ?? []
        )));
        expect(nativeMessages.some(({ message }) => (
            message?.includes('event=request_start') && message.includes('method="settings.get"')
        ))).toBe(false);

        await expectNoUnexpectedErrors(page, pageErrors, consoleErrors);
    });

    test('an unwitnessed identifier cannot copy an unavailable OOBI', async ({ page }) => {
        test.setTimeout(300_000);
        await page.goto('/fortweb/app/index.html');
        await page.getByRole('button', { name: 'Vaults', exact: true }).click();
        await page.getByRole('button', { name: 'Initialize New Vault' }).click();
        await page.locator('[data-create-vault-form] input[name="name"]').fill('OOBI sharing');
        await page.locator('[data-dialog-submit]').click();
        await page.getByRole('button', { name: 'Open', exact: true }).click();
        await expect(page.getByRole('heading', { name: 'Local Identifiers', exact: true })).toBeVisible();
        await page.getByRole('button', { name: 'Add Identifier' }).click();
        const dialog = page.getByRole('dialog', { name: 'Create Identifier' });
        await dialog.getByRole('textbox', { name: 'Alias' }).fill('Unwitnessed Alice');
        await dialog.getByRole('button', { name: 'Create', exact: true }).click();
        await page.getByRole('link', { name: 'Unwitnessed Alice' }).click();
        await expect(page.getByRole('heading', { name: 'Identifier Summary' })).toBeVisible();
        await expect(page.getByRole('button', { name: 'Copy prefix' })).toBeEnabled();
        await expect(page.getByRole('button', { name: 'Copy OOBI' })).toBeDisabled();
        await expect(page.getByText('No witnessed OOBI is available.')).toBeVisible();
    });

    test('fixture index route lists deterministic fixture pages', async ({ page }) => {
        const pageErrors = collectUnexpectedPageErrors(page);
        const consoleErrors = collectUnexpectedConsoleErrors(page);

        await page.goto('/fortweb/app/index.html#/_fixtures');

        await expect(page.getByRole('heading', { name: 'Fixture Routes' })).toBeVisible();
        await expect(page.getByRole('link', { name: 'vaults/populated' })).toBeVisible();
        await expect(page.getByRole('link', { name: 'watchers/populated' })).toBeVisible();

        await expectNoUnexpectedErrors(page, pageErrors, consoleErrors);
    });

    test('imports a schema file, lists it and reads it after reopening', async ({ page }) => {
        test.setTimeout(180_000);
        const pageErrors = collectUnexpectedPageErrors(page);
        const consoleErrors = collectUnexpectedConsoleErrors(page);
        const vaultName = `schema-catalog-${Date.now()}`;
        const schema = {
            $id: 'EBhe4sbCirew9B30xD7MbeHSNlmdljRbk_pSgPKXWJQ5',
            $schema: 'http://json-schema.org/draft-07/schema#',
            title: 'FortWeb fixture contact',
            type: 'object',
            properties: { name: { type: 'string' } },
            required: ['name'],
        };

        await page.goto('/fortweb/app/index.html');
        await page.getByRole('button', { name: 'Vaults', exact: true }).click();
        await page.getByText('Initialize New Vault').click();
        await page.locator('[data-create-vault-form] input[name="name"]').fill(vaultName);
        await page.locator('[data-dialog-submit]').click();
        await expect(page.getByRole('heading', { name: `Open ${vaultName}` })).toBeVisible();
        await page.getByRole('button', { name: 'Open', exact: true }).click();
        await expect(page.getByRole('heading', { name: 'Local Identifiers', exact: true })).toBeVisible();

        const credentials = page.getByRole('link', { name: 'Credentials', exact: true });
        await expect(credentials).toBeVisible();
        await credentials.click();
        await expect(page.getByRole('heading', { name: 'Issued Credentials', exact: true })).toBeVisible();
        await expect(page.getByText('Delivery settings', { exact: true })).toHaveCount(0);
        await expect(page.locator('.lk-table-empty-action').getByRole('button', { name: 'Issue Credential' })).toBeVisible();
        const nav = page.getByRole('navigation', { name: 'Credentials' });
        for (const [name, icon] of Object.entries({
            'Issued Credentials': 'out-badge.svg', 'Received Credentials': 'in-badge.svg', Activity: 'swap_horiz.svg', Schema: 'schema.svg',
        })) {
            await expect(nav.getByRole('link', { name, exact: true }).locator('img')).toHaveAttribute('src', `./assets/icons/${icon}`);
        }
        await page.getByRole('link', { name: 'Received Credentials' }).click();
        await expect(page.getByRole('button', { name: 'Request credential…' })).toBeVisible();
        await page.getByRole('link', { name: 'Schema', exact: true }).click();
        await expect(page.getByRole('heading', { name: 'Credential Schemas', exact: true })).toBeVisible();
        await page.getByRole('button', { name: 'Add Schema' }).click();

        const add = page.getByRole('dialog', { name: 'Add Schema' });
        const input = add.getByLabel('Schema JSON file');
        const submit = add.getByRole('button', { name: 'Import schema' });
        await input.setInputFiles({
            name: 'invalid.json',
            mimeType: 'application/json',
            buffer: Buffer.from(JSON.stringify({ ...schema, title: 'Wrong digest' })),
        });
        await submit.click();
        await expect(add.getByRole('alert')).toHaveText('Schema must be valid JSON Schema with a matching SAID.');
        await input.setInputFiles({
            name: 'contact.json',
            mimeType: 'application/json',
            buffer: Buffer.from(JSON.stringify(schema)),
        });
        await submit.click();
        const row = page.getByRole('row').filter({ hasText: schema.title });
        async function checkDefinition() {
            const detail = page.getByRole('dialog', { name: schema.title });
            await detail.getByText('Schema definition', { exact: true }).click();
            await expect(detail.getByLabel('Schema definition JSON')).toHaveValue(new RegExp(schema.$id));
            await page.keyboard.press('Escape');
        }
        await row.getByRole('button', { name: 'Actions' }).click();
        await row.getByRole('button', { name: 'View', exact: true }).click();
        await checkDefinition();
        await page.getByRole('button', { name: 'Lock vault' }).click();
        await expect(page.getByRole('heading', { name: `Open ${vaultName}` })).toBeVisible();
        await page.getByRole('button', { name: 'Open', exact: true }).click();
        await expect(page.getByRole('heading', { name: 'Credential Schemas', exact: true })).toBeVisible();
        await page.setViewportSize({ width: 390, height: 844 });
        const card = page.getByRole('article').filter({ hasText: schema.title });
        await card.getByRole('button', { name: 'View', exact: true }).click();
        await checkDefinition();
        await expectNoUnexpectedErrors(page, pageErrors, consoleErrors.filter((text) =>
            !(text.includes('method="schemas.importJson"') && text.includes('code="VALIDATION"')),
        ));
    });

    test('identifiers fixture renders populated table state', async ({ page }) => {
        const pageErrors = collectUnexpectedPageErrors(page);
        const consoleErrors = collectUnexpectedConsoleErrors(page);

        await page.goto('/fortweb/app/index.html#/_fixtures/identifiers/populated');

        await expect(page).toHaveTitle(/Identifiers \| FortWeb/);
        await expect(page.getByText('Local Identifiers')).toBeVisible();
        await expect(page.getByRole('link', { name: 'primary-aid' })).toBeVisible();

        await expectNoUnexpectedErrors(page, pageErrors, consoleErrors);
    });

    test('witness fixture renders hosted witness account state', async ({ page }) => {
        const pageErrors = collectUnexpectedPageErrors(page);
        const consoleErrors = collectUnexpectedConsoleErrors(page);

        await page.goto('/fortweb/app/index.html#/_fixtures/witnesses/account');

        await expect(page).toHaveTitle(/KERI Foundation Witnesses \| FortWeb/);
        await expect(page.getByText('Hosted Witnesses')).toBeVisible();
        await expect(page.getByRole('cell', { name: 'KF Witness wan-0' })).toBeVisible();

        await expectNoUnexpectedErrors(page, pageErrors, consoleErrors);
    });
});

test('two wallets review, accept, and decline credentials through Credentials', { tag: '@two-wallet-acceptance' }, async ({ baseURL }) => {
    const boot = process.env['FORTWEB_LIVE_BOOT_URL']?.trim();
    const mailbox = process.env['FORTWEB_LIVE_MAILBOX_URL']?.trim();
    if (process.env['FORTWEB_REQUIRE_IPEX'] !== '1') {
        test.skip(!boot, 'Set FORTWEB_LIVE_BOOT_URL to opt into the local KF stack.');
    }
    expect(boot, 'The credential acceptance gate requires FORTWEB_LIVE_BOOT_URL.').toBeTruthy();
    if (process.env['FORTWEB_REQUIRE_IPEX'] === '1') {
        expect(mailbox, 'The credential acceptance gate requires the disposable mailbox URL.').toBeTruthy();
    }
    test.setTimeout(240_000);
    expect(new URL(boot!).hostname).toBe('127.0.0.1');
    const profiles = await mkdtemp(path.join(tmpdir(), 'fortweb-credentials-'));
    const contexts: BrowserContext[] = [];
    async function launch(alias: string) {
        const context = await chromium.launchPersistentContext(path.join(profiles, alias), { baseURL, serviceWorkers: 'block' });
        contexts.push(context);
        await restrictToApplicationOrigin(context);
        if (new URL(boot!).origin !== 'http://127.0.0.1:9723') {
            await context.route('**/_fortweb_proxy/http/127.0.0.1:9723/**', route => route.abort('blockedbyclient'));
        }
        return context.pages()[0];
    }
    const schema = {
        $id: 'EAUGBxrW3UskaqovFFWn_K9aqzB8tEHdWGEzNI-OY-lZ', $schema: 'https://json-schema.org/draft/2020-12/schema',
        title: 'Membership Credential', version: '1.0.0', type: 'object', required: ['v', 'd', 'i', 's', 'a'],
        properties: { v: { type: 'string' }, d: { type: 'string' }, i: { type: 'string' }, s: { type: 'string' },
            a: { type: 'object', required: ['nickname'], properties: { nickname: { title: 'Nickname', type: 'string' } } } },
    };
    const link = (page: Page, name: string) => page.getByRole('link', { name, exact: true });
    const button = (page: Page, name: string) => page.getByRole('button', { name, exact: true });
    const dialog = (page: Page, name: string) => page.getByRole('dialog', { name, exact: true });
    async function enroll(page: Page, alias: string) {
        await page.goto('/fortweb/app/');
        await button(page, 'Vaults').click();
        await button(page, 'Initialize New Vault').click();
        await page.locator('[data-create-vault-form] input[name="name"]').fill(alias);
        await page.locator('[data-dialog-submit]').click();
        await button(page, 'Open').click();
        await link(page, 'KERI Foundation').click();
        await page.getByLabel('Boot Service URL').fill(boot!);
        await button(page, 'Check Boot Connection').click();
        await expect(page.locator('[data-kf-boot-url-label]')).toHaveText(new URL(boot!).origin, { timeout: 30_000 });
        await expect(page.locator('[data-kf-connection-badge]')).toHaveText('Connected', { timeout: 30_000 });
        await page.getByLabel('Account Alias').fill(alias);
        await page.getByLabel('Witness Profile').selectOption('1-of-1');
        await button(page, 'Start Hosted Onboarding').click();
        await expect(page.getByText('Hosted onboarding complete.', { exact: true })).toBeVisible({ timeout: 50_000 });
        await link(page, 'Back').click();
        await link(page, alias).click();
        await page.getByText('Delivery settings', { exact: true }).click();
        await button(page, 'Provision mailbox').click();
        const endpoint = page.getByLabel('Published mailbox OOBI');
        await expect(endpoint).toHaveValue(/\/mailbox\//, { timeout: 60_000 });
        const oobi = await endpoint.inputValue();
        if (mailbox) expect(new URL(oobi).origin).toBe(new URL(mailbox).origin);
        return oobi;
    }
    async function prepare(page: Page, alias: string, oobi: string) {
        await link(page, 'Credentials').click();
        await link(page, 'Schema').click();
        await button(page, 'Add Schema').click();
        await page.getByLabel('Schema JSON file').setInputFiles({ name: 'membership.json', mimeType: 'application/json', buffer: Buffer.from(JSON.stringify(schema)) });
        await button(page, 'Import schema').click();
        await expect(page.getByRole('cell', { name: schema.title })).toBeVisible();
        await link(page, 'Back').click();
        await link(page, 'Remote Identifiers').click();
        await button(page, 'Add Remote Identifier').click();
        const add = dialog(page, 'Add Remote Identifier');
        await add.getByLabel('Alias').fill(alias);
        await add.getByLabel('OOBI URL').fill(oobi);
        await add.getByRole('button', { name: 'Resolve OOBI', exact: true }).click();
        await expect(link(page, alias)).toBeVisible({ timeout: 30_000 });
    }
    async function inspect(page: Page, list: string) {
        await link(page, list).click();
        await button(page, 'Actions').click();
        await button(page, 'View').click();
        const detail = dialog(page, 'Credential details');
        await expect(detail.getByText('Alice', { exact: true })).toBeVisible();
        await detail.getByText('Credential identifier', { exact: true }).click();
        const said = await detail.locator('code:visible').innerText();
        await detail.getByRole('button', { name: 'Close', exact: true }).last().click();
        return said;
    }
    try {
        const issuer = await launch('Issuer');
        const holder = await launch('Holder');
        const issuerOobi = await enroll(issuer, 'Issuer');
        const holderOobi = await enroll(holder, 'Holder');
        expect(holderOobi).not.toBe(issuerOobi);
        await prepare(issuer, 'Holder', holderOobi);
        await prepare(holder, 'Issuer', issuerOobi);
        await link(holder, 'Credentials').click();
        await link(holder, 'Received Credentials').click();
        await button(holder, 'Request credential…').click();
        await holder.getByRole('combobox', { name: 'To', exact: true }).selectOption({ label: 'Issuer' });
        await holder.getByRole('combobox', { name: 'Credential type', exact: true }).selectOption({ label: schema.title });
        await button(holder, 'Send request').click();
        await issuer.locator('.ui-toast').filter({ hasText: 'New credential activity.' })
            .getByRole('button', { name: 'Review', exact: true }).click({ timeout: 30_000 });
        await button(issuer, `Review request · ${schema.title} · Holder`).click();
        await button(issuer, 'Create credential').click();
        const issue = dialog(issuer, 'Issue Credential');
        await issue.getByRole('checkbox', { name: /Use Issuer for credential issuance/ }).check();
        await issue.getByRole('combobox', { name: 'Issuer authentication' }).selectOption({ label: 'Issuer signature' });
        await issue.getByRole('textbox', { name: /Nickname/ }).fill('Alice');
        await issue.getByRole('button', { name: 'Issue Credential', exact: true }).click();
        await button(issuer, 'Send offer').click();
        await link(holder, 'Activity').click();
        await button(holder, `Review offer · ${schema.title} · Issuer`).click();
        await expect(dialog(holder, 'Review offer').getByText('Alice', { exact: true })).toBeVisible();
        await button(holder, 'Agree to credential').click();
        await button(issuer, `Ready to send credential · ${schema.title} · Holder`).click();
        await button(issuer, 'Send credential').click();
        await expect(button(holder, `Review credential · ${schema.title} · Issuer`)).toBeVisible({ timeout: 30_000 });
        await link(holder, 'Received Credentials').click();
        await expect(holder.getByRole('heading', { name: 'No received credentials', exact: true })).toBeVisible();
        await link(holder, 'Review in Activity (1)').click();
        await button(holder, `Review credential · ${schema.title} · Issuer`).click();
        await button(holder, 'Add credential').click();
        await expect(issuer.getByRole('cell', { name: 'Accepted' })).toBeVisible({ timeout: 30_000 });
        const said = await inspect(issuer, 'Issued Credentials');
        expect(said).toMatch(/^E[A-Za-z0-9_-]{43}$/);
        expect(await inspect(holder, 'Received Credentials')).toBe(said);
        await button(issuer, 'Actions').click();
        await button(issuer, 'Grant').click();
        await button(issuer, 'Send credential').click();
        await link(holder, 'Activity').click();
        await button(holder, `Review credential · ${schema.title} · Issuer`).click();
        await button(holder, 'Decline').click();
        await link(issuer, 'Activity').click();
        await expect(issuer.getByRole('cell', { name: 'Declined' })).toBeVisible({ timeout: 30_000 });
        for (const context of contexts) expect(rejectedExternalRequests.get(context)).toEqual([]);
        await Promise.all(contexts.splice(0).map(context => context.close()));
        for (const [alias, section] of [['Issuer', 'Issued Credentials'], ['Holder', 'Received Credentials']]) {
            const page = await launch(alias);
            await page.goto('/fortweb/app/');
            await button(page, 'Vaults').click();
            await dialog(page, 'Vault switcher').getByRole('button', { name: new RegExp(alias) }).click();
            await button(page, 'Open').click();
            await link(page, 'Credentials').click();
            expect(await inspect(page, section)).toBe(said);
            expect(rejectedExternalRequests.get(page.context())).toEqual([]);
        }
    } finally {
        await Promise.all(contexts.map(context => context.close()));
        await rm(profiles, { recursive: true, force: true });
    }
});
