// The credential schema declares the order, labels and types of the issue form.
export interface FieldDefinition {
    type?: string;
    title?: string;
    description?: string;
    format?: string;
    const?: unknown;
    enum?: unknown[];
    properties?: Record<string, FieldDefinition>;
    required?: string[];
    oneOf?: FieldDefinition[];
    anyOf?: FieldDefinition[];
    additionalProperties?: boolean;
}

export function objectDefinition(definition?: FieldDefinition): FieldDefinition | undefined {
    if (definition?.type === "object" || definition?.properties) return definition;
    return (definition?.oneOf || definition?.anyOf || []).map(objectDefinition).find(Boolean);
}

export function fieldLabel(key: string, definition?: FieldDefinition): string {
    const words = key.replace(/([a-z])([A-Z])/g, "$1 $2").replace(/[_-]/g, " ");
    return definition?.title || definition?.description?.split(/ RFC-?3339/)[0] || (key === "dt" ? "Date" : "") || (words.charAt(0).toUpperCase() + words.slice(1));
}

export function attributeFields(container: HTMLElement, schema: FieldDefinition): () => Record<string, unknown> {
    container.replaceChildren();
    const attributes = objectDefinition(schema.properties?.a);
    if (!attributes) throw new Error("This credential type needs an expanded attribute section.");
    const readFields = (parent: HTMLElement, definition: FieldDefinition, root: boolean) => {
        const readers = new Map<string, () => unknown>();
        for (const [name, field] of Object.entries(definition.properties || {})) {
            if (root && ["d", "i", "u"].includes(name)) continue;
            if (field.const !== undefined) {
                readers.set(name, () => field.const);
                continue;
            }
            const label = fieldLabel(name, field);
            const nested = objectDefinition(field);
            if (nested) {
                const group = document.createElement("fieldset");
                const legend = document.createElement("legend");
                legend.textContent = label;
                group.append(legend);
                parent.append(group);
                const read = readFields(group, nested, false);
                readers.set(name, read);
                continue;
            }
            const required = definition.required?.includes(name) || false;
            const choices = field.enum || (field.type === "boolean" ? [true, false] : null);
            const input = choices ? document.createElement("select") : document.createElement("input");
            if (input instanceof HTMLSelectElement) {
                input.add(new Option("Choose…", ""));
                choices.forEach((value, index) => input.add(new Option(String(value), String(index))));
            } else if (["integer", "number"].includes(field.type)) {
                input.type = "number";
                input.step = field.type === "integer" ? "1" : "any";
            } else if (field.type === "string" || !field.type) {
                if (field.format === "date") input.type = "date";
                if (field.format === "date-time" || name === "dt") {
                    input.type = "datetime-local";
                    input.step = "1";
                    const date = new Date();
                    input.value = new Date(+date - date.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
                }
            } else {
                throw new Error(`This credential type uses an unsupported field: ${label}.`);
            }
            const wrapper = document.createElement("label");
            wrapper.className = "field";
            wrapper.append(label + (required ? " *" : ""), input);
            parent.append(wrapper);
            input.required = required;
            readers.set(name, () => {
                if (!input.value) return undefined;
                if (choices) return choices[Number(input.value)];
                if (input.type === "number") return Number(input.value);
                if (input.type === "datetime-local") return new Date(input.value).toISOString();
                return input.value;
            });
        }
        return () => Object.fromEntries([...readers].map(([key, read]) => [key, read()])
            .filter(([, value]) => value !== undefined));
    };
    if (Object.keys(attributes.properties || {}).length || attributes.additionalProperties === false) {
        return readFields(container, attributes, true);
    }

    // The built-in ACM schema allows arbitrary named attributes.
    const rows = document.createElement("div");
    const add = document.createElement("button");
    add.type = "button";
    add.className = "button button--ghost";
    add.textContent = "Add field";
    const append = () => {
        const row = document.createElement("div");
        row.className = "detail-grid";
        row.innerHTML = '<label class="field">Field name<input required></label><label class="field">Value<input required></label>';
        rows.append(row);
    };
    add.onclick = append;
    append();
    container.append(rows, add);
    return () => {
        const values = new Map<string, string>();
        for (const row of rows.children) {
            const [key, value] = row.querySelectorAll("input");
            const name = key.value.trim();
            if (!name || values.has(name)) throw new Error("Use a different name for each field.");
            values.set(name, value.value);
        }
        return Object.fromEntries(values);
    };
}
