import { identifiersHref } from "../../app/router.js";
import { escapeHtml, toneClass } from "../../shared/dom.js";
import { showToast } from "../../ui/composites/toast.js";
import { badgeHtml } from "../../ui/primitives/badge.js";

interface VaultRecord {
    id: string;
    alias: string;
}

interface WitnessRecord {
    alias: string;
    status: string;
}

interface IdentifierRecord {
    alias: string;
    prefix: string;
    status: string;
    statusTone: string;
    sequenceNumber: number | string;
    kelEvents: number | string;
    witnessCount: number | string;
    lastEventDigest: string;
    oobi: string;
    witnesses: WitnessRecord[];
}

interface IdentifierDetailProps {
    vault: VaultRecord;
    identifier: IdentifierRecord;
    getMailbox(): Promise<Mailbox>;
    provisionMailbox(): Promise<Mailbox>;
}

interface Mailbox {
    status: string;
    oobi?: string;
}

export function renderIdentifierDetailPage({ vault, identifier, getMailbox, provisionMailbox }: IdentifierDetailProps) {
    const witnessPills = identifier.witnesses.length
        ? identifier.witnesses
              .map((witness) => badgeHtml({ label: `${witness.alias} · ${witness.status}`, tone: "neutral" }))
              .join("")
        : badgeHtml({ label: "No witnesses provisioned", tone: "neutral" });

    return {
        title: identifier.alias,
        html: `
            <section class="page-grid page-grid--detail">
                <header class="page-header">
                    <div>
                        <p class="page-header__eyebrow">${escapeHtml(vault.alias)}</p>
                        <h1>${escapeHtml(identifier.alias)}</h1>
                        <p>
                            Local identifier state stays scoped to this vault route while witness and event facts remain read-only here.
                        </p>
                    </div>
                    <div class="page-header__actions">
                        <a class="button button--secondary" href="${identifiersHref(vault.id)}">Back to Identifiers</a>
                    </div>
                </header>
                <section class="detail-card detail-card--identifier">
                    <div class="detail-card__header">
                        <div class="detail-card__title">
                            <h2>Identifier Summary</h2>
                            <p class="muted mono">${escapeHtml(identifier.prefix)}</p>
                        </div>
                        <span class="${toneClass(identifier.statusTone)}">${escapeHtml(identifier.status)}</span>
                    </div>
                    <div class="summary-grid">
                        <div class="summary-item">
                            <span>Sequence Number</span>
                            <span>${identifier.sequenceNumber}</span>
                        </div>
                        <div class="summary-item">
                            <span>KEL Events</span>
                            <span>${identifier.kelEvents}</span>
                        </div>
                        <div class="summary-item">
                            <span>Witnesses</span>
                            <span>${identifier.witnessCount}</span>
                        </div>
                    </div>
                </section>
                <section class="page-columns">
                    <section class="section-card">
                        <h2>Event State</h2>
                        <dl class="detail-grid">
                            <div class="detail-item">
                                <dt>Prefix</dt>
                                <dd class="mono">
                                    <span>${escapeHtml(identifier.prefix)}</span>
                                    <button class="icon-button icon-button--inline" type="button"
                                            data-copy="${escapeHtml(identifier.prefix)}"
                                            aria-label="Copy prefix">
                                        <img src="./assets/icons/copy.svg" alt="" width="16" height="16">
                                    </button>
                                </dd>
                            </div>
                            <div class="detail-item">
                                <dt>Last Event Digest</dt>
                                <dd class="mono">${escapeHtml(identifier.lastEventDigest)}</dd>
                            </div>
                            <div class="detail-item">
                                <dt>OOBI</dt>
                                <dd class="mono">
                                    <span>${escapeHtml(identifier.oobi || "No witnessed OOBI is available.")}</span>
                                    <button class="icon-button icon-button--inline" type="button"
                                            data-copy="${escapeHtml(identifier.oobi)}"
                                            aria-label="Copy OOBI" ${identifier.oobi ? "" : "disabled"}>
                                        <img src="./assets/icons/copy.svg" alt="" width="16" height="16">
                                    </button>
                                </dd>
                            </div>
                            <div class="detail-item">
                                <dt>Vault</dt>
                                <dd>${escapeHtml(vault.alias)}</dd>
                            </div>
                        </dl>
                    </section>
                    <section class="section-card">
                        <h2>Witness Status</h2>
                        <div class="meta-pill-row">
                            ${witnessPills}
                        </div>
                    </section>
                </section>
                <details class="section-card">
                    <summary>Delivery settings</summary>
                    <p role="status" data-delivery></p>
                    <button type="button" class="button button--secondary" data-provision hidden>Provision mailbox</button>
                    <label class="field" data-endpoint hidden>Published mailbox OOBI<input readonly></label>
                </details>
            </section>
        `,
        setup(root: HTMLElement): void {
            const delivery = root.querySelector<HTMLElement>("[data-delivery]")!;
            const settings = delivery.closest("details")!;
            const provision = settings.querySelector<HTMLButtonElement>("[data-provision]")!;
            const endpoint = settings.querySelector<HTMLLabelElement>("[data-endpoint]")!;
            async function loadMailbox(create: boolean) {
                if (provision.disabled) return;
                provision.disabled = true;
                delivery.textContent = create ? "Provisioning mailbox…" : "Checking mailbox…";
                try {
                    const mailbox = await (create ? provisionMailbox() : getMailbox());
                    delivery.textContent = mailbox.status === "active" ? "Mailbox active." : mailbox.status === "unavailable"
                        ? "Complete hosted onboarding to provision a mailbox." : "Provision a mailbox to receive messages for this identifier.";
                    provision.hidden = mailbox.status === "active" || mailbox.status === "unavailable";
                    endpoint.hidden = !mailbox.oobi;
                    endpoint.querySelector("input")!.value = mailbox.oobi || "";
                } catch (error) {
                    delivery.textContent = String(error);
                } finally {
                    provision.disabled = false;
                }
            }
            settings.ontoggle = () => { if (settings.open) void loadMailbox(false); };
            provision.onclick = () => { void loadMailbox(true); };
            root.querySelectorAll("[data-copy]").forEach((button) => {
                if (!(button instanceof HTMLElement)) {
                    return;
                }
                button.addEventListener("click", async () => {
                    const text = button.dataset.copy || "";
                    try {
                        await navigator.clipboard.writeText(text);
                        showToast({ message: "Copied to clipboard.", tone: "success", durationMs: 2000 });
                    } catch {
                        showToast({ message: "Copy failed. Select and copy manually.", tone: "error", durationMs: 3000 });
                    }
                });
            });
        },
    };
}
