import { createModal } from "../../ui/composites/modal.js";

export function credentialDialog(title: string, body: string) {
    let working = false;
    const modal = createModal({
        canDismiss: () => !working,
        title,
        body: `<form class="credential-form">${body}<p class="status-line" role="alert"></p>
            <div class="credential-actions"></div></form>`,
        onClose: () => window.removeEventListener("hashchange", modal.close),
    });
    const form = modal.element.querySelector("form")!;
    const status = form.querySelector<HTMLElement>('[role="alert"]')!;
    const actions = form.querySelector<HTMLElement>(".credential-actions")!;
    form.onsubmit = event => event.preventDefault();
    function action(label: string, work: () => void | Promise<void>, primary = false) {
        const button = document.createElement("button");
        button.type = primary ? "submit" : "button";
        button.className = "button button--" + (primary ? "primary" : "ghost");
        button.textContent = label;
        button.onclick = async event => {
            event.preventDefault();
            if (primary && !form.reportValidity()) return;
            const controls = Array.from(form.querySelectorAll<HTMLButtonElement | HTMLInputElement | HTMLSelectElement>("input:enabled, select:enabled, button:enabled"));
            working = true;
            controls.forEach(control => { control.disabled = true; });
            status.textContent = "";
            try { await work(); }
            catch (error) { status.textContent = error instanceof Error ? error.message : "The wallet could not complete this action."; }
            finally { working = false; controls.forEach(control => { control.disabled = false; }); }
        };
        actions.append(button);
        return button;
    }
    modal.open();
    window.addEventListener("hashchange", modal.close, { once: true });
    return { form, actions, status, action, close: modal.close };
}
