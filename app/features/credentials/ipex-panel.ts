import { credentialsHref, type CredentialSection } from "../../app/router.js";
import { renderPaginatedTable } from "../../shared/components.js";
import { escapeHtml as esc, formatDateLabel } from "../../shared/dom.js";
import { METHODS } from "../../runtime/method-catalog.js";
import { attributeFields, fieldLabel, objectDefinition, type FieldDefinition } from "./attribute-fields.js";
import { credentialDialog } from "./credential-dialog.js";
import type { SchemaRecord, SchemaSummary } from "./schemas-page.js";

interface Identifier { aid: string; alias: string; witnessCount?: number }
type Sad = Record<string, unknown> & { d: string; i: string; s: string | { $id: string }; a?: Record<string, unknown> };
type Inventory = { credential: Sad; sender: string; recipient: string; stamp: string; authentication?: string; status?: string; error?: string };
type Message = {
    said: string; route: string; sender: string; recipient: string; prior?: string;
    stamp: string; authentication?: string; reviewIssue?: string; plan?: unknown; delivery?: string; credential?: Sad;
};
interface History extends Record<string, unknown> {
    messages: Message[];
    issued: Inventory[];
    received: Inventory[];
    mailbox?: { status: string; oobi?: string };
    pollError?: string;
    defaultSchema?: string;
    defaultSchemaIssuer?: string;
    defaultSchemaDefinition?: Record<string, unknown>;
}
export interface IpexPanelProps {
    identifiers: Identifier[];
    remotes: Identifier[];
    request<T extends Record<string, unknown>>(method: string, params: Record<string, unknown>, timeoutMs?: number): Promise<T>;
}
interface Page {
    vaultId: string; section: CredentialSection; schemas: SchemaSummary[];
    getSchema(said: string): Promise<SchemaRecord>;
}

function options(items: { value: string; title: string }[], selected = "") {
    return items.map(({ value, title }) =>
        `<option value="${esc(value)}" ${value === selected ? "selected" : ""}>${esc(title)}</option>`).join("");
}
function schemaId(credential: Sad): string {
    return typeof credential.s === "string" ? credential.s : credential.s.$id;
}
function requestSchema(row: Message): string {
    const plan = row?.plan;
    return Array.isArray(plan) && typeof plan[0]?.[0]?.[0] === "string" ? plan[0][0][0] : "";
}
function verb(row: Message) { return row.route.replace(/^\/ipex\//, ""); }

export function createIpexPanel({ identifiers, remotes, request }: IpexPanelProps, page: Page) {
    const element = document.createElement("section");
    element.className = "credential-page";
    element.innerHTML = `<label class="field credential-filter" data-identity>Your identifier<select data-local></select></label><div data-inventory></div><div data-notice role="status"></div>
        <p class="status-line is-neutral" role="status" data-status></p>
        <p class="status-line" role="status" data-poll-error></p>`;
    const content = element.querySelector<HTMLElement>("[data-inventory]")!;
    const notice = element.querySelector<HTMLElement>("[data-notice]")!;
    const status = element.querySelector<HTMLElement>("[data-status]")!;
    const pollError = element.querySelector<HTMLElement>("[data-poll-error]")!;
    const local = element.querySelector<HTMLSelectElement>("[data-local]")!;
    element.querySelector<HTMLElement>("[data-identity]").hidden = identifiers.length < 2;
    const selectedKey = `credentials.identifier.${page.vaultId}`;
    const people = [...identifiers, ...remotes];
    local.innerHTML = options(identifiers.map(id => ({ value: id.aid, title: id.alias })), sessionStorage.getItem(selectedKey));
    let history: History = { messages: [], issued: [], received: [] };
    let listening = false;
    let refreshSerial = 0;
    let activityFilter = "all";
    const name = (aid: string) => {
        const alias = people.find(id => id.aid === aid)?.alias;
        if (!alias) return aid;
        return people.some(id => id.aid !== aid && id.alias === alias) ? `${alias} (${aid.slice(-8)})` : alias;
    };
    const contacts = () => remotes.filter(id => id.aid !== local.value)
        .map(id => ({ value: id.aid, title: name(id.aid) }));
    const schemas = () => {
        const rows = [...page.schemas];
        if (history.defaultSchema && !rows.some(row => row.said === history.defaultSchema)) {
            rows.push({ said: history.defaultSchema, title: "ACM Default Schema", issuer: history.defaultSchemaIssuer });
        }
        return rows;
    };
    const title = (said: string) => schemas().find(s => s.said === said)?.title || "Unknown credential type";
    const authLabel = (mode: string) => ({ registry: "Registry", anchor: "Issuer KEL anchor", signature: "Issuer signature" }[mode] || mode);
    const schemaOptions = (selected?: string) => {
        const rows = schemas();
        return options(rows.map(s => ({ value: s.said, title: rows.some(other => other.said !== s.said && other.title === s.title)
            ? `${s.title} (${s.said.slice(-8)})` : s.title })), selected);
    };
    const activityUrl = credentialsHref(page.vaultId, "activity");
    function chain(tip: Message): Message[] {
        const rows = [tip];
        const seen = new Set([tip.said]);
        for (let previous = tip.prior; previous && !seen.has(previous);) {
            const row = history.messages.find(item => item.said === previous);
            if (!row) break;
            rows.unshift(row);
            seen.add(row.said);
            previous = row.prior;
        }
        return rows;
    }
    function credentialOf(row: Message) {
        return chain(row).reverse().find(item => item.credential)?.credential;
    }
    function typeOf(row: Message) {
        const credential = credentialOf(row);
        return title(credential ? schemaId(credential) : requestSchema(chain(row)[0]));
    }
    function disposition(row: Message) {
        const incoming = row.recipient === local.value;
        if (row.delivery === "failed") return "Delivery failed";
        if (row.delivery === "pending") return "Pending delivery";
        switch (verb(row)) {
            case "apply": return incoming ? "Review request" : "Waiting for issuer";
            case "offer": return incoming ? "Review offer" : "Waiting for agreement";
            case "agree": return incoming ? "Ready to send credential" : "Waiting for credential";
            case "grant": return incoming ? "Review credential" : "Waiting for acceptance";
            case "admit": return "Accepted";
            case "spurn": return "Declined";
            default: return "";
        }
    }
    const definitions = new Map<string, FieldDefinition>();
    async function schemaDefinition(said: string) {
        if (!definitions.has(said)) {
            const definition = said === history.defaultSchema && history.defaultSchemaDefinition
                ? history.defaultSchemaDefinition : (await page.getSchema(said)).definition;
            definitions.set(said, definition);
        }
        return definitions.get(said);
    }
    function details(credential: Sad, recipient: string) {
        const attributeSchema = objectDefinition(definitions.get(schemaId(credential))?.properties?.a);
        const entries: [string, unknown][] = [
            ["Issued by", name(credential.i)], ["Credential subject", name(String(credential.a?.i || ""))], ["Recipient", name(recipient)],
            ...Object.entries(credential.a || {}).filter(([key]) => !["d", "i", "u"].includes(key))
                .map(([key, value]): [string, unknown] => [fieldLabel(key, attributeSchema?.properties?.[key]), value]),
        ];
        // Keep every disclosed section available even when the schema has nested values.
        for (const [key, label] of [["A", "Attribute blocks"], ["e", "Supporting credentials"], ["r", "Terms"]]) {
            if (credential[key]) entries.push([label, credential[key]]);
        }
        if (!credential.r) entries.push(["Terms", "No rules attached."]);
        const valueHtml = (value: unknown): string => {
            if (typeof value !== "object" || value === null) return esc(value);
            return `<dl>${Object.entries(value).map(([key, val]) =>
                `<dt>${esc(fieldLabel(key))}</dt><dd>${valueHtml(val)}</dd>`).join("")}</dl>`;
        };
        return `<h3>${esc(title(schemaId(credential)))}</h3><dl class="detail-grid">${entries.map(([key, val]) =>
            `<div class="detail-item"><dt>${esc(key)}</dt><dd>${valueHtml(val)}</dd></div>`).join("")}</dl>`;
    }
    async function send(dialog: ReturnType<typeof credentialDialog>, args: Record<string, unknown>, outcome: string) {
        const result = await request("ipex.send", { aid: local.value, ...args });
        dialog.close();
        status.textContent = result.delivery === "failed"
            ? (args.action === "admit" ? "Credential added. Acknowledgment delivery failed." : "Exchange saved. Delivery failed.") +
                " Open Activity to retry sending." : outcome;
        await load();
    }
    function ready() {
        if (local.value) return true;
        status.textContent = "Create a local identifier before issuing or requesting a credential.";
        return false;
    }
    function startRequest(selected = "") {
        if (!ready()) return;
        const dialog = credentialDialog("Request credential", `<p>Ask an issuer for a new credential.</p>
            <label class="field">To<select name="recipient" required><option value="">Choose an issuer</option>${options(contacts())}</select></label>
            <label class="field">Credential type<select name="schema" required><option value="">Choose credential type</option>${schemaOptions(selected)}</select></label>`);
        dialog.action("Cancel", dialog.close);
        dialog.action("Send request", () => send(dialog, { action: "apply",
            recipient: dialog.form.querySelector<HTMLSelectElement>('[name="recipient"]').value,
            schema: dialog.form.querySelector<HTMLSelectElement>('[name="schema"]').value,
        }, "Request sent. The issuer can review it in Activity."), true);
        if (!contacts().length) dialog.status.textContent = "Add the issuer in Remote Identifiers first.";
    }
    type ReceiptApproval = { tip: string; missing: { sn: number; said: string }[] };
    async function reviewWitnesses(summary: string, complete: (approval: ReceiptApproval, close?: () => void) => Promise<void>) {
        const review = await request<{ tip: string; missing: { sn: number; said: string; effect: string }[] }>(
            METHODS.credentialsReviewIssuance, { aid: local.value });
        const approval = { tip: review.tip, missing: review.missing.map(({ sn, said }) => ({ sn, said })) };
        async function authenticate() {
            if (!identifiers.find(id => id.aid === local.value)?.witnessCount && !review.missing.length) {
                await complete(approval);
                return;
            }
            const auth = credentialDialog("Witness authentication", `<p>${esc(summary)}</p>
                <p>This issuance commits to ${esc(name(local.value))}’s key event log.
                Authenticate with this wallet’s enrolled witness account to collect receipts.</p>`);
            auth.action("Back", auth.close);
            auth.action("Authenticate", () => complete(approval, auth.close), true);
        }
        if (review.missing.length) {
            const recovery = credentialDialog("Review witness recovery", `<p>These events need witness receipts before issuance.</p>
                <ul>${review.missing.map(event => `<li>Event ${esc(event.sn)} · ${esc(event.effect)}</li>`).join("")}</ul>`);
            recovery.action("Back", recovery.close);
            recovery.action("Approve recovery", () => { recovery.close(); return authenticate(); }, true);
        } else await authenticate();
    }

    function issue(prior?: Message, afterIssue?: (credential: Sad) => void) {
        if (!ready()) return;
        const fixedSchema = prior && requestSchema(prior);
        const dialog = credentialDialog("Issue Credential", `
            <label class="field">Credential type *<select name="schema" required ${prior ? "disabled" : ""}>
                <option value="">Choose credential type</option>${schemaOptions(fixedSchema)}</select></label>
            <label data-enable hidden><input type="checkbox" name="enable"> Use ${esc(name(local.value))} for credential issuance with this schema</label>
            <label class="field">Issuer authentication<select name="authentication">
                <option value="registry">Registry</option><option value="anchor">Issuer KEL anchor</option>
                <option selected value="signature">Issuer signature</option></select></label>
            <p class="muted" data-auth-help></p>
            <fieldset ${prior ? "hidden" : ""}><legend>Recipient Type</legend>
                <label><input type="radio" name="kind" value="remote" checked> Remote Identifier</label>
                <label><input type="radio" name="kind" value="local"> Local Identifier</label></fieldset>
            <label class="field">Recipient Identifier<select name="recipient" required ${prior ? "disabled" : ""}>
                <option value="">Choose a recipient</option>${options(prior ? [{ value: prior.sender, title: name(prior.sender) }] : contacts(), prior?.sender)}</select></label>
            <fieldset data-attributes hidden><legend>Credential Attributes</legend><div class="credential-fields"></div></fieldset>`);
        const schema = dialog.form.querySelector<HTMLSelectElement>('[name="schema"]');
        const recipient = dialog.form.querySelector<HTMLSelectElement>('[name="recipient"]');
        const fields = dialog.form.querySelector<HTMLElement>(".credential-fields");
        const mode = dialog.form.querySelector<HTMLSelectElement>('[name="authentication"]');
        const enable = dialog.form.querySelector<HTMLInputElement>('[name="enable"]');
        const clarify = () => {
            dialog.form.querySelector("[data-auth-help]").textContent = {
                signature: `Signed by ${name(local.value)}. This credential has no revocation registry.`,
                registry: "Creates a local registry and anchors its issued state in your key event log. Sharing requires registry publication and an observer.",
                anchor: "Adds a permanent credential commitment to your key event log. The recipient can verify it against that log.",
            }[mode.value];
        };
        mode.onchange = clarify;
        clarify();
        for (const radio of dialog.form.querySelectorAll<HTMLInputElement>('[name="kind"]')) {
            radio.onchange = () => {
                if (prior) return;
                const peers = radio.value === "local"
                    ? identifiers.filter(id => id.aid !== local.value).map(id => ({ value: id.aid, title: name(id.aid) })) : contacts();
                recipient.innerHTML = '<option value="">Choose a recipient</option>' + options(peers);
            };
        }
        let read: (() => Record<string, unknown>) | undefined;
        dialog.action("Cancel", dialog.close);
        async function complete(approval?: ReceiptApproval, closeAuth?: () => void) {
            const result = await request<{ said: string; status: string; error?: string }>(METHODS.credentialsIssue, {
                aid: local.value, recipient: recipient.value, schema: schema.value, attributes: read(),
                prior: prior?.said, authentication: mode.value, enableIssuance: enable.checked, approval,
            }, 120_000);
            closeAuth?.();
            const schemaRow = page.schemas.find(row => row.said === schema.value);
            if (schemaRow) schemaRow.issuer = local.value;
            dialog.close();
            status.textContent = result.status === "pending" ? "Issuance needs attention. Open the issued record to resume."
                : mode.value === "registry" ? "Local registry issuance saved." : "Credential issued and saved. Choose how to share it.";
            await load();
            if (!element.isConnected) return;
            const saved = history.issued.find(record => record.credential.d === result.said);
            if (saved && afterIssue && saved.status !== "pending" && !saved.credential.rd) afterIssue(saved.credential);
            else if (saved) showRecord(saved, true, true);
        }
        const submit = dialog.action("Issue Credential", async () => {
            if (!read) throw new Error("Select a supported credential type.");
            if (mode.value === "signature") await complete();
            else await reviewWitnesses(`Issue ${title(schema.value)} to ${name(recipient.value)} using ${authLabel(mode.value)}.`, complete);
        }, true);
        let generation = 0;
        async function selectSchema() {
            const current = ++generation;
            const issuer = schemas().find(row => row.said === schema.value)?.issuer;
            enable.closest("label").hidden = !schema.value || Boolean(issuer);
            enable.checked = false;
            enable.required = !issuer && Boolean(schema.value);
            read = undefined;
            submit.disabled = true;
            fields.replaceChildren();
            fields.parentElement.hidden = true;
            dialog.status.textContent = "";
            if (!schema.value) return;
            if (issuer && issuer !== local.value) {
                dialog.status.textContent = `This schema uses ${name(issuer)} as its issuer. Select that identifier in Credentials.`;
                return;
            }
            try {
                const definition = await schemaDefinition(schema.value);
                if (current !== generation) return;
                const requiredRegistry = Array.isArray(definition.required) && definition.required.includes("rd");
                const acceptsRegistry = definition.additionalProperties !== false || Boolean((definition.properties as Record<string, unknown>)?.rd);
                for (const option of mode.options) option.disabled = option.value === "registry" ? !acceptsRegistry : requiredRegistry;
                if (requiredRegistry) mode.value = "registry";
                else if (!acceptsRegistry && mode.value === "registry") mode.value = "signature";
                clarify();
                read = attributeFields(fields, definition);
                fields.parentElement.hidden = false;
                submit.disabled = false;
            } catch (error) { if (current === generation) dialog.status.textContent = String(error); }
        }
        schema.onchange = () => { void selectSchema(); };
        void selectSchema();
        if (!contacts().length && !prior) dialog.status.textContent = "Add a recipient in Remote Identifiers first.";
    }
    function share(credential: Sad, recipient: string, action: "offer" | "grant", prior?: Message) {
        const offer = action === "offer";
        const dialog = credentialDialog(offer ? "Offer credential" : "Grant credential",
            details(credential, recipient) + (offer
                ? "<p>The recipient can review the complete credential before agreeing to delivery.</p>"
                : "<p>This shares the whole credential with the recipient.</p>"));
        dialog.action("Cancel", dialog.close);
        dialog.action(offer ? "Send offer" : "Send credential", () => send(dialog, {
            action, recipient, prior: prior?.said, credentialSaid: credential.d,
        }, offer ? "Offer sent. The recipient can agree or decline." : "Credential sent. The recipient can review it before adding it."), true);
    }
    function showRecord(record: Inventory, issued: boolean, created = false) {
        const dialog = credentialDialog(record.status === "pending" ? "Pending issuance" : created ? "Credential issued" : "Credential details",
            details(record.credential, record.recipient) +
            (record.authentication ? `<p>Issuer authentication: ${esc(authLabel(record.authentication))}</p>` : "") +
            (record.status === "pending" ? `<p>Pending verification. ${esc(record.error)}</p>` :
                record.credential.rd ? "<p>Locally verified registry issuance. Sharing requires an authorized registry publisher and independent status verification.</p>" : "") +
            '<details><summary>Credential identifier</summary><code class="mono"></code></details>');
        dialog.form.querySelector("code").textContent = record.credential.d;
        dialog.action("Close", dialog.close);
        if (record.status === "pending") dialog.action("Resume issuance", () =>
            reviewWitnesses(`Resume issuance of ${title(schemaId(record.credential))} to ${name(record.recipient)}.`, async (approval, closeAuth) => {
                const result = await request(METHODS.credentialsIssue, { aid: local.value, resume: record.credential.d, approval }, 120_000);
                if (result.status === "pending") throw new Error(String(result.error));
                closeAuth?.();
                dialog.close();
                await load();
            }), true);
        else if (issued && !record.credential.rd) dialog.action("Grant…", () => { dialog.close(); share(record.credential, record.recipient, "grant"); }, true);
    }
    async function review(row: Message) {
        const action = verb(row);
        const credential = credentialOf(row);
        const incoming = row.recipient === local.value;
        if (credential && schemas().some(s => s.said === schemaId(credential))) {
            try { await schemaDefinition(schemaId(credential)); }
            catch (error) { status.textContent = String(error); return; }
            if (!element.isConnected) return;
        }
        if (action === "apply" && incoming) {
            const matching = history.issued.filter(item => item.status !== "pending" && !item.credential.rd && item.recipient === row.sender && schemaId(item.credential) === requestSchema(row));
            const dialog = credentialDialog("Review request", `<h3>${esc(typeOf(row))}</h3>
                <p>${esc(name(row.sender))} is asking ${esc(name(local.value))} for a new credential.</p>
                <label class="field">Response<select name="response"><option value="offer">Send offer</option><option value="grant">Send credential</option></select></label>
                <label class="field">Credential<select name="credential"><option value="">Create a credential for this request</option>
                ${options(matching.map(r => ({ value: r.credential.d, title: title(schemaId(r.credential)) + " · " + formatDateLabel(r.stamp) })), matching.length === 1 ? matching[0].credential.d : "")}</select></label>
                <div data-preview></div>`);
            const select = dialog.form.querySelector<HTMLSelectElement>('[name="credential"]');
            const response = dialog.form.querySelector<HTMLSelectElement>('[name="response"]');
            dialog.action("Close", dialog.close);
            dialog.action("Decline", () => send(dialog, { action: "spurn", prior: row.said }, "Request declined. The requester will be notified."));
            const exact = matching.find(item => item.credential.d === select.value)?.credential;
            if (exact && !exact.r && !exact.e) response.value = "grant";
            const confirm = dialog.action("", () => {
                const saved = matching.find(r => r.credential.d === select.value);
                if (!saved) {
                    const choice = response.value as "offer" | "grant";
                    dialog.close();
                    issue(row, result => share(result, row.sender, choice, row));
                    return;
                }
                return send(dialog, { action: response.value, prior: row.said, credentialSaid: saved.credential.d },
                    response.value === "offer" ? "Offer sent. The requester can agree or decline." : "Credential sent. The requester can now review it.");
            }, true);
            function preview() {
                const saved = matching.find(r => r.credential.d === select.value);
                confirm.textContent = saved ? response.selectedOptions[0].text : "Create credential";
                dialog.form.querySelector("[data-preview]").innerHTML = saved ? details(saved.credential, saved.recipient)
                    : "<p>Create a credential for this request, then review and send it.</p>";
            }
            select.onchange = response.onchange = preview;
            preview();
            return;
        }
        const actionable = incoming && ["offer", "agree", "grant"].includes(action);
        const recipient = action === "agree" ? row.sender : row.recipient;
        const dialog = credentialDialog(actionable ? { offer: "Review offer", agree: "Review agreement", grant: "Review credential" }[action]
            : "Exchange details", (credential ? details(credential, recipient) : `<h3>${esc(typeOf(row))}</h3>`) +
            `<p>${esc(row.reviewIssue || (actionable ? {
                offer: "Review the complete credential. Agreeing requests the authenticated evidence. You can add the credential after delivery.",
                agree: name(row.sender) + " agreed to receive this credential. Sending shares the whole credential.",
                grant: "Review the values before adding this credential. Adding it confirms receipt to " + name(row.sender) + ".",
            }[action] : disposition(row)))}</p>` + (credential ? `<details><summary>Verification details</summary>
                <p>${esc(row.authentication ? "Issuer authentication: " + authLabel(row.authentication) :
                    action === "offer" ? "The issuer supplies authentication evidence on delivery." : disposition(row))}</p>
                <code class="mono">${esc(credential.d)}</code></details>` : ""));
        dialog.action("Close", dialog.close);
        if (actionable && (action !== "grant" || !row.prior)) {
            dialog.action("Decline", () => send(dialog, { action: "spurn", prior: row.said }, "Exchange declined."));
        }
        if (actionable && credential && !row.reviewIssue) {
            const [label, next, outcome] = {
                offer: ["Agree to credential", "agree", "Agreement sent. The issuer can now send the credential."],
                agree: ["Send credential", "grant", "Credential sent. The holder can review it."],
                grant: ["Add credential", "admit", "Credential added to Received Credentials. Acknowledgment sent."],
            }[action];
            dialog.action(label, () => send(dialog, { action: next, prior: row.said }, outcome), true);
        } else if (row.delivery === "failed" || row.delivery === "pending") {
            dialog.action("Retry sending", async () => {
                const result = await request("ipex.retry", { aid: local.value, said: row.said });
                if (result.delivery === "failed") throw new Error(String(result.error || "Delivery failed."));
                dialog.close();
                await load();
            }, true);
        }
    }

    function render() {
        const parents = new Set(history.messages.map(row => row.prior));
        const tips = history.messages.filter(row => !parents.has(row.said)).reverse();
        const pending = tips.filter(row => row.recipient === local.value && !["admit", "spurn"].includes(verb(row)));
        notice.replaceChildren();
        if (pending.length && page.section !== "activity") {
            const link = document.createElement("a");
            link.href = activityUrl;
            link.textContent = `Review in Activity (${pending.length})`;
            notice.append("Credential exchanges need your attention. ", link);
        }
        if (page.section === "schema") return;
        if (page.section === "activity") {
            const activity = renderPaginatedTable({
                title: "Credential Activity", titleTag: "h1", icon: "./assets/icons/swap_horiz.svg",
                emptyTitle: "No credential exchanges yet.", emptyText: "",
                addButtonText: "Refresh", onAdd: () => { void load(); },
                columns: [{ key: "type", label: "Credential" }, { key: "peer", label: "Contact" },
                    { key: "status", label: "Status" }, { key: "date", label: "Updated" }],
                rows: tips.filter(row => activityFilter === "all" ||
                    (activityFilter === "history") === ["admit", "spurn"].includes(verb(row))).map(row => ({
                    type: typeOf(row), peer: name(row.sender === local.value ? row.recipient : row.sender),
                    date: formatDateLabel(row.stamp), status: disposition(row), row,
                })),
                rowActions: [{ key: "review", label: "View exchange" }], onAction: item => review(item.row),
            });
            content.innerHTML = activity.html;
            activity.setup(content.firstElementChild);
            const header = content.querySelector(".lk-table-header");
            const filter = document.createElement("label");
            filter.className = "field credential-filter";
            filter.innerHTML = `Show<select>${options([
                { title: "All exchanges", value: "all" }, { title: "In progress", value: "active" },
                { title: "History", value: "history" }], activityFilter)}</select>`;
            filter.onchange = () => { activityFilter = filter.querySelector("select").value; render(); };
            header.after(filter);
            if (pending.length) {
                const actions = document.createElement("div");
                actions.className = "credential-attention";
                for (const row of pending) {
                    const button = document.createElement("button");
                    button.className = "button button--ghost";
                    button.textContent = `${disposition(row)} · ${typeOf(row)} · ${name(row.sender)}`;
                    button.onclick = () => review(row);
                    actions.append(button);
                }
                filter.after(actions);
            }
            return;
        }

        const issued = page.section === "issued";
        const table = renderPaginatedTable({
            title: issued ? "Issued Credentials" : "Received Credentials", titleTag: "h1",
            icon: issued ? "./assets/icons/out-badge.svg" : "./assets/icons/in-badge.svg",
            showAddInEmptyState: true,
            addButtonText: issued ? "Issue Credential" : "Request credential…",
            onAdd: () => issued ? issue() : startRequest(),
            columns: [{ key: "type", label: "Credential" }, { key: "peer", label: issued ? "Recipient" : "From" },
                { key: "status", label: "Status" }, { key: "date", label: issued ? "Created" : "Accepted" }],
            rows: (issued ? history.issued : history.received).map(row => ({
                type: title(schemaId(row.credential)), peer: name(issued ? row.recipient : row.sender),
                status: issued ? row.status === "pending" ? "Pending verification" : row.credential.rd ? "Issued locally" : "Authenticated" : "Accepted", date: formatDateLabel(row.stamp), row,
            })),
            rowActions: ({ row }) => (issued && !row.credential.rd && row.status !== "pending"
                ? ["View", "Offer", "Grant"] : ["View"]).map(key => ({ key, label: key })),
            onAction: ({ row }, action) => action === "View" ? showRecord(row, issued)
                : share(row.credential, row.recipient, action === "Offer" ? "offer" : "grant"),
            emptyTitle: issued ? "No issued credentials" : "No received credentials",
            emptyText: "",
        });
        content.innerHTML = table.html;
        table.setup(content.firstElementChild);
    }

    async function load(startListener = false) {
        const aid = local.value;
        if (!aid || !element.isConnected) return;
        const serial = ++refreshSerial;
        try {
            let result = await request<History>("ipex.history", { aid });
            if (startListener && result.mailbox?.status === "active") {
                result = await request<History>("ipex.listen", { aid });
                listening = true;
            }
            if (aid !== local.value || serial !== refreshSerial || !element.isConnected) return;
            const changed = JSON.stringify(history) !== JSON.stringify(result);
            history = { ...result, issued: result.issued || [], received: result.received || [] };
            if (changed) render();
            pollError.textContent = result.pollError || "";
        } catch (error) {
            if (aid === local.value && serial === refreshSerial && element.isConnected) status.textContent = String(error);
        }
    }
    local.onchange = () => {
        sessionStorage.setItem(selectedKey, local.value);
        history = { messages: [], issued: [], received: [] };
        listening = false;
        status.textContent = "";
        pollError.textContent = "";
        render();
        void load(true);
    };
    async function start() {
        render();
        if (!local.value) {
            status.textContent = "Create a local identifier before issuing or requesting a credential.";
            return;
        }
        await load(true);
        const tick = async () => {
            if (!element.isConnected) return;
            if (listening && !document.hidden) await load();
            if (element.isConnected) window.setTimeout(tick, 2000);
        };
        window.setTimeout(tick, 2000);
    }
    return { element, content, startRequest, start };
}
