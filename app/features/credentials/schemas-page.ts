import { METHODS } from "../../runtime/method-catalog.js";
import { escapeHtml as esc } from "../../shared/dom.js";
import { renderPaginatedTable } from "../../shared/components.js";
import { type CredentialSection } from "../../app/router.js";
import { credentialDialog } from "./credential-dialog.js";
import { createIpexPanel, type IpexPanelProps } from "./ipex-panel.js";

export interface SchemaSummary {
    said: string;
    title: string;
    version?: string;
    description?: string;
    issuer?: string;
}

export interface SchemaRecord extends SchemaSummary {
    definition: Record<string, unknown>;
}

interface SchemasPageProps {
    vaultId: string;
    section: CredentialSection;
    schemas: SchemaSummary[];
    ipex: IpexPanelProps;
    getSchema(said: string): Promise<SchemaRecord>;
    importSchema(document: string, issuer?: string): Promise<SchemaRecord>;
}

function schemaCatalog(props: SchemasPageProps, startRequest: (schema: string) => void): HTMLElement {
    const root = document.createElement("section");
    const rows = props.schemas;
    function render() {
        const list = renderPaginatedTable({
            title: "Credential Schemas", titleTag: "h1", icon: "./assets/icons/schema.svg",
            addButtonText: "Add Schema", showAddInEmptyState: true, emptyTitle: "No credential schemas",
            emptyText: "", rows: rows.map(row => ({ ...row,
                issuerName: props.ipex.identifiers.find(id => id.aid === row.issuer)?.alias || "—",
                issuable: row.issuer ? "Yes" : "No",
            })),
            columns: [{ key: "title", label: "Schema Name" }, { key: "version", label: "Version" },
                { key: "issuable", label: "Issuable" }, { key: "issuerName", label: "Issuer" }, { key: "description", label: "Description" }],
            rowActions: [{ key: "view", label: "View" }, { key: "request", label: "Request credential" }],
            onAdd: add,
            onAction: (row, action) => { if (action === "view") void view(row); else startRequest(row.said); },
        });
        root.innerHTML = list.html;
        list.setup(root.firstElementChild);
    }
    function issuerControls(issuer = "") {
        return `<label><input type="checkbox" name="enable" ${issuer ? "checked" : ""}> Use for Credential Issuance</label>
            <label class="field" data-issuer ${issuer ? "" : "hidden"}>Issuer Identifier<select name="issuer">
            <option value="">Select an issuer</option>${props.ipex.identifiers.map(id =>
                `<option value="${esc(id.aid)}" ${id.aid === issuer ? "selected" : ""}>${esc(id.alias)}</option>`).join("")}</select></label>`;
    }
    function issuerChoice(form: HTMLFormElement) {
        const enable = form.querySelector<HTMLInputElement>('[name="enable"]');
        const select = form.querySelector<HTMLSelectElement>('[name="issuer"]');
        enable.onchange = () => {
            select.closest<HTMLElement>("[data-issuer]").hidden = !enable.checked;
            select.required = enable.checked;
        };
        return () => enable.checked ? select.value : "";
    }
    async function view(row: SchemaSummary) {
        const dialog = credentialDialog(row.title || "Credential schema",
            issuerControls(row.issuer) + '<p data-description></p><details><summary>Schema definition</summary><textarea aria-label="Schema definition JSON" readonly rows="12"></textarea></details>');
        dialog.action("Close", dialog.close);
        const selected = issuerChoice(dialog.form);
        dialog.action("Save", async () => {
            const { schema } = await props.ipex.request<{ schema: SchemaRecord }>(METHODS.schemasSetIssuer, { said: row.said, issuer: selected() });
            rows.splice(rows.findIndex(item => item.said === row.said), 1, schema);
            render();
            dialog.close();
        }, true);
        try {
            const { definition } = await props.getSchema(row.said);
            dialog.form.querySelector("p").textContent = String(definition.description || row.title);
            dialog.form.querySelector("textarea").value = JSON.stringify(definition, null, 2);
        } catch (error) { dialog.status.textContent = String(error); }
    }
    function add() {
        const dialog = credentialDialog("Add Schema",
            '<label class="field">Schema JSON file<input type="file" accept=".json,application/json" required></label>' + issuerControls());
        const selected = issuerChoice(dialog.form);
        dialog.action("Cancel", dialog.close);
        dialog.action("Import schema", async () => {
            const file = dialog.form.querySelector("input").files?.[0];
            if (!file) return;
            if (file.size > 256 * 1024) throw new Error("Schema document must be 256 KiB or smaller.");
            const source = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
            const schema = await props.importSchema(source, selected() || undefined);
            const index = rows.findIndex(row => row.said === schema.said);
            if (index < 0) rows.push(schema); else rows[index] = schema;
            rows.sort((a, b) => a.title.localeCompare(b.title));
            render();
            dialog.close();
        }, true);
    }
    render();
    return root;
}

export function renderSchemasPage(props: SchemasPageProps) {
    return {
        title: "Credentials",
        render(container: HTMLElement) {
            const panel = createIpexPanel(props.ipex, props);
            container.replaceChildren(panel.element);
            if (props.section === "schema") panel.content.append(schemaCatalog(props, panel.startRequest));
            void panel.start();
        },
    };
}
