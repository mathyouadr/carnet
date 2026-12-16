import { useEffect, useState } from "react";
import { Link2 } from "lucide-react";
import { api } from "../api";
import { useApp } from "./store";
import { t } from "../i18n";
import { Modal } from "../ui/Popover";
import { dmDate, ShareRow } from "./shares";

/** Settings > Shared pages: every live share of the owner, with its last visit, and revoke. */
export function SharesPage({ onClose }: { onClose: () => void }) {
  const app = useApp();
  const [rows, setRows] = useState<ShareRow[] | null>(null);
  const load = async () => {
    const r = await api.get<{ results: ShareRow[] }>("/api/shares");
    setRows(r.results);
    window.dispatchEvent(new CustomEvent("carnet:shares-changed"));
  };
  useEffect(() => { load().catch((e) => app.toast(String(e?.message || e))); }, []); // eslint-disable-line
  const revoke = async (id: string) => {
    try { await api.del(`/api/shares/${id}`); app.toast(t("Link revoked")); await load(); }
    catch (e: any) { app.toast(String(e?.message || e)); }
  };
  return (
    <Modal onClose={onClose} wide>
      <div className="cn-settings cn-shares">
        <h2>{t("Shared pages")}</h2>
        {rows && rows.length === 0 && <p className="cn-muted">{t("No shared pages.")}</p>}
        {rows && rows.length > 0 && (
          <table className="cn-shares-table">
            <thead><tr><th>{t("Title")}</th><th>{t("Access")}</th><th>{t("Created")}</th><th>{t("Last visit")}</th><th /></tr></thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.id}>
                  <td>{app.byId.get(r.page_id)?.title || t("Untitled")}</td>
                  <td>{r.kind === "edit" ? t("Edit") : t("Read")}</td>
                  <td>{dmDate(r.created_at)}</td>
                  <td>{r.last_seen_at ? dmDate(r.last_seen_at) : t("Never")}</td>
                  <td><button type="button" className="cn-btn" onClick={() => revoke(r.id)}><Link2 size={14} /> <span>{t("Revoke")}</span></button></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </Modal>
  );
}
