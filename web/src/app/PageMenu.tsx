import { useRef, useState } from "react";
import { Star, StarOff, Copy, CornerUpRight, Link2, ExternalLink, Trash2, PanelTop, Save, Send, FolderOpen, FileX } from "lucide-react";
import { api, Summary } from "../api";
import { pagePath, useApp } from "./store";
import { t } from "../i18n";
import { MenuItem, MenuSep, Popover } from "../ui/Popover";
import { MoveDialog } from "./Dialogs";
import { guestCaps } from "./guest";
import { BOOT } from "../api";
import { isLocalSource, localMenu } from "./localFiles";
import { closeFile, revealFile, saveAsCarnet, sendToServer } from "./localActions";

const caps = guestCaps(BOOT);

export type MenuAnchor = HTMLElement | DOMRect;

/** The actions of a page, as a popover anchored to an element or to a point (right-click, long press). */
export function PageMenu({ page, anchor, onClose }: { page: Summary; anchor: MenuAnchor; onClose: () => void }) {
  const app = useApp();
  const [move, setMove] = useState(false);
  const link = () => navigator.clipboard?.writeText(location.origin + pagePath(page.id)).then(() => app.toast(t("Link copied")));
  if (move) return <MoveDialog page={page} onClose={onClose} />;
  const lm = localMenu(page, app.local);
  const local = isLocalSource(page.source);
  // a file action: close the menu, run it, then reload the tree (and open the new root when there is one)
  const fileAct = (run: () => Promise<string | null | undefined | void>) => async () => {
    onClose();
    try {
      const go = await run();
      await app.refresh();
      if (go) app.navigate(go);
    } catch (e: any) { app.toast(String(e?.message || e)); }
  };
  return (
    <Popover anchor={anchor} onClose={onClose} width={240}>
      {app.pageId !== page.id && <MenuItem icon={<ExternalLink size={15} />} onClick={() => { app.navigate(page.id); onClose(); }}>{t("Open")}</MenuItem>}
      {!app.mobile && <MenuItem icon={<PanelTop size={15} />} onClick={() => { app.openTab(page.id); onClose(); }}>{t("Open in new tab")}</MenuItem>}
      {page.readonly || !caps.edit ? (
        <MenuItem icon={<Link2 size={15} />} onClick={() => { link(); onClose(); }}>{t("Copy link")}</MenuItem>
      ) : <>
        {caps.favorites && <MenuItem icon={page.favorite ? <StarOff size={15} /> : <Star size={15} />} onClick={async () => {
          onClose();
          try { await api.post(`/api/pages/${page.id}`, { favorite: !page.favorite }); await app.refresh(); }
          catch (e: any) { app.toast(String(e?.message || e)); }
        }}>{page.favorite ? t("Remove from favorites") : t("Add to favorites")}</MenuItem>}
        <MenuItem icon={<Link2 size={15} />} onClick={() => { link(); onClose(); }}>{t("Copy link")}</MenuItem>
        <MenuItem icon={<Copy size={15} />} onClick={async () => {
          onClose();
          try { const c = await api.post(`/api/pages/${page.id}/duplicate`); await app.refresh(); app.navigate(c.id); }
          catch (e: any) { app.toast(String(e?.message || e)); }
        }}>{t("Duplicate")}</MenuItem>
        {!local && <MenuItem icon={<CornerUpRight size={15} />} onClick={() => setMove(true)}>{t("Move to")}</MenuItem>}
        {lm.saveAsCarnet && <MenuItem icon={<Save size={15} />} onClick={fileAct(async () => {
          const r = await saveAsCarnet(page.id);
          if (r) app.toast(t("Saved as a .carnet file"));
          return r?.root;
        })}>{t("Save as .carnet…")}</MenuItem>}
        <MenuSep />
        <MenuItem danger icon={<Trash2 size={15} />} onClick={() => { app.trashPage(page.id); onClose(); }}>{t("Move to trash")}</MenuItem>
      </>}
      {(lm.sendToServer || lm.showInFolder || lm.closeFile) && <>
        <MenuSep />
        {lm.sendToServer && <MenuItem icon={<Send size={15} />} onClick={fileAct(async () => {
          const root = await sendToServer(page.source as string);
          if (root) app.toast(t("Sent to My Carnet"));
          return root;
        })}>{t("Send to My Carnet")}</MenuItem>}
        {lm.showInFolder && <MenuItem icon={<FolderOpen size={15} />} onClick={() => { onClose(); revealFile(page.source as string).catch((e: any) => app.toast(String(e?.message || e))); }}>{t("Show in folder")}</MenuItem>}
        {lm.closeFile && <MenuItem icon={<FileX size={15} />} onClick={fileAct(async () => { await closeFile(page.source as string); })}>{t("Close file")}</MenuItem>}
      </>}
    </Popover>
  );
}

/** Props that open a menu on right-click, and on a long press for touch (iOS never fires contextmenu). */
export function useContextTrigger(open: (at: DOMRect) => void) {
  const timer = useRef<number>(0);
  const fired = useRef(false);
  const clear = () => { clearTimeout(timer.current); };
  return {
    onContextMenu: (e: React.MouseEvent) => {
      e.preventDefault(); e.stopPropagation();
      if (fired.current) { fired.current = false; return; }
      open(new DOMRect(e.clientX, e.clientY, 0, 0));
    },
    onTouchStart: (e: React.TouchEvent) => {
      const tt = e.touches[0];
      clear();
      timer.current = window.setTimeout(() => { fired.current = true; open(new DOMRect(tt.clientX, tt.clientY, 0, 0)); }, 520);
    },
    onTouchMove: clear, onTouchEnd: clear, onTouchCancel: clear,
  };
}
