import { createDialog } from "../../components/dialog";
import { button, element } from "../../ui";
import type { CanvasWorkspace } from "./model";

export function createWorkspaceRemoveDialog(
  remove: (workspace: CanvasWorkspace) => Promise<void>,
  onRemoved: (workspace: CanvasWorkspace) => void,
  announce: (message: string) => void,
) {
  const { dialog, header } = createDialog({
    id: "remove-workspace-title",
    title: "Remove workspace",
    closeLabel: "Close remove workspace",
    className: "form-dialog",
  });
  const form = element("form");
  const description = element("p");
  description.id = "remove-workspace-description";
  dialog.setAttribute("aria-describedby", description.id);
  const error = element("p", "form-error");
  error.setAttribute("role", "alert");
  const actions = element("div", "workspace-remove-actions");
  const cancel = button("Cancel", undefined, "primary-button");
  cancel.autofocus = true;
  cancel.onclick = () => dialog.close();
  const confirm = button("Remove workspace", undefined, "primary-button destructive-button");
  confirm.type = "submit";
  actions.append(cancel, confirm);
  form.append(header, description, error, actions);
  dialog.append(form);

  let pending = false;
  return (workspace: CanvasWorkspace) => {
    if (pending || dialog.open) return;
    description.textContent = `Remove “${workspace.name}”, its project files, and its runs? This cannot be undone.`;
    error.textContent = "";
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (pending) return;
      pending = true;
      confirm.disabled = true;
      confirm.textContent = "Removing…";
      error.textContent = "";
      try {
        await remove(workspace);
        dialog.close();
        onRemoved(workspace);
      } catch (cause) {
        const message = cause instanceof Error ? cause.message : "Could not remove workspace.";
        error.textContent = message;
        if (!dialog.open) announce(message);
      } finally {
        pending = false;
        confirm.disabled = false;
        confirm.textContent = "Remove workspace";
      }
    };
    dialog.showModal();
  };
}
