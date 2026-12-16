import { useState } from "react";
import { createPortal } from "react-dom";
import { t } from "../i18n";
import { hasMyName, setMyName } from "../collab/identity";

/** The name a guest shows to the others (cursors, presence). Shown once per browser, before the first edit (edit
 *  links must give one) or before the guest joins the presence (read links may skip: "Anonymous"). */
export function GuestName({ kind }: { kind: "read" | "edit" }) {
  const [open, setOpen] = useState(() => !hasMyName());
  const [name, setName] = useState("");
  if (!open) return null;
  const save = (v: string) => { setMyName(v); setOpen(false); };
  return createPortal(
    <div className="cn-modal-bg">
      <form className="cn-modal cn-guest-name" role="dialog" onSubmit={(e) => { e.preventDefault(); if (name.trim()) save(name); }}>
        <h2>{t("Your name")}</h2>
        <p className="cn-muted">{t("Other people editing this page see this name next to your cursor.")}</p>
        <input className="cn-input" autoFocus maxLength={40} value={name} placeholder={t("Your name")}
          onChange={(e) => setName(e.target.value)} />
        <div className="cn-guest-name-btns">
          {kind === "read" && <button type="button" className="cn-btn" onClick={() => save(t("Anonymous"))}>{t("Skip")}</button>}
          <button type="submit" className="cn-btn primary" disabled={!name.trim()}>{t("Continue")}</button>
        </div>
      </form>
    </div>,
    document.body,
  );
}
