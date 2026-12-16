// What a guest (a share link) may do. The owner (no guest in the boot) has everything. Pure: no DOM, no BOOT import.

export type GuestBoot = { guest?: { kind: "read" | "edit" } };

export type GuestCaps = {
  edit: boolean; search: boolean; ai: boolean; settings: boolean; favorites: boolean; graph: boolean;
  importExport: boolean; versions: boolean; trashEmpty: boolean;
};

/** The features of this boot. A guest gets only what its link allows: editing for an edit link, nothing else. */
export function guestCaps(boot: GuestBoot): GuestCaps {
  const g = boot.guest;
  if (!g) return { edit: true, search: true, ai: true, settings: true, favorites: true, graph: true, importExport: true, versions: true, trashEmpty: true };
  return { edit: g.kind === "edit", search: false, ai: false, settings: false, favorites: false, graph: false, importExport: false, versions: false, trashEmpty: false };
}

/** True when a page id is in the shared tree (the bootstrap tree is the guest's whole world). */
export function inScope(id: string, ids: { has(id: string): boolean }): boolean {
  return !!id && ids.has(id);
}
