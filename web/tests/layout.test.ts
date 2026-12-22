import { test } from "node:test";
import assert from "node:assert/strict";
import { collectBlocks, parseLayout, planLayout, ROLE_COLORS } from "../src/editor/layout.ts";

const txt = (text: string, styles: any = {}) => ({ type: "text", text, styles });
const para = (id: string, ...content: any[]) => ({ id, type: "paragraph", props: {}, content, children: [] });

test("collectBlocks: text blocks in order, nested ones too, flags bold and heading level", () => {
  const blocks = [
    { id: "h", type: "heading", props: { level: 2 }, content: [txt("Intro")], children: [] },
    para("d", txt("Définition", { bold: true })),
    para("e"),
    { id: "t", type: "toggleListItem", props: {}, content: [txt("Plus")], children: [para("c", txt("dedans"))] },
    { id: "img", type: "image", props: {}, children: [] },
  ];
  assert.deepEqual(collectBlocks(blocks), [
    { id: "h", type: "heading", text: "Intro", level: 2 },
    { id: "d", type: "paragraph", text: "Définition", bold: true },
    { id: "t", type: "toggleListItem", text: "Plus" },
    { id: "c", type: "paragraph", text: "dedans" },
  ]);
});

test("parseLayout: tolerates fences and chatter, drops unknown ids, clamps level, defaults role", () => {
  const ids = new Set(["a", "b", "c"]);
  const answer = "Voici :\n```json\n{\"titles\":[{\"id\":\"a\",\"level\":1,\"role\":\"chapter\"},{\"id\":\"zz\",\"level\":2,\"role\":\"section\"},"
    + "{\"id\":\"b\",\"level\":7,\"role\":\"weird\"},{\"id\":\"a\",\"level\":2,\"role\":\"section\"}]}\n```";
  assert.deepEqual(parseLayout(answer, ids), [
    { id: "a", level: 1, role: "chapter" },
    { id: "b", level: 4, role: "subsection" },
  ]);
  assert.throws(() => parseLayout("pas de json", ids));
  assert.throws(() => parseLayout("{\"x\": 1}", ids));
});

test("planLayout: paragraph becomes a coloured heading, bold removed, text unchanged", () => {
  const blocks: Record<string, any> = {
    d: para("d", txt("Définition", { bold: true, italic: true })),
    ok: { id: "ok", type: "heading", props: { level: 1, textColor: "red" }, content: [txt("Chapitre 1")], children: [] },
    long: para("long", txt("x".repeat(300))),
    code: { id: "code", type: "codeBlock", props: {}, content: [txt("x = 1")], children: [] },
  };
  const ups = planLayout([
    { id: "d", level: 3, role: "definition" },
    { id: "ok", level: 1, role: "chapter" },
    { id: "long", level: 2, role: "section" },
    { id: "code", level: 2, role: "section" },
  ], (id) => blocks[id]);
  assert.equal(ups.length, 1);
  assert.equal(ups[0].id, "d");
  assert.equal(ups[0].after.type, "heading");
  assert.equal(ups[0].after.props.level, 3);
  assert.equal(ups[0].after.props.textColor, ROLE_COLORS.definition);
  assert.deepEqual(ups[0].after.content, [txt("Définition", { italic: true })]);
  assert.equal(ups[0].before.type, "paragraph");
});

test("numbered list items: number sent to the model and kept in the title", () => {
  const li = (id: string, text: string, props: any = {}) => ({ id, type: "numberedListItem", props, content: [txt(text)], children: [] });
  const blocks = [li("a", "Un"), li("b", "Deux"), para("p", txt("x")), li("c", "Trois", { start: 5 })];
  const got = collectBlocks(blocks);
  assert.deepEqual(got.map((b) => b.text), ["1) Un", "2) Deux", "x", "5) Trois"]);
  const nums = new Map(got.filter((b) => b.num).map((b) => [b.id, b.num!] as [string, number]));
  const ups = planLayout([{ id: "b", level: 2, role: "section" }], (id) => blocks.find((b) => b.id === id), nums);
  assert.deepEqual(ups[0].after.content, [txt("2) "), txt("Deux")]);
  assert.equal(ups[0].after.type, "heading");
});

test("role colours: definitions green, chapters red", () => {
  assert.equal(ROLE_COLORS.definition, "green");
  assert.equal(ROLE_COLORS.chapter, "red");
});

test("a block that vanished while the model was answering is skipped, the others are still laid out", () => {
  const blocks: Record<string, any> = { a: para("a", txt("Chapitre")), b: para("b", txt("Section")) };
  // "gone" was deleted during the request: find() no longer knows it
  const ups = planLayout([
    { id: "gone", level: 1, role: "chapter" },
    { id: "a", level: 1, role: "chapter" },
    { id: "b", level: 2, role: "section" },
  ], (id) => blocks[id]);
  assert.deepEqual(ups.map((u) => u.id), ["a", "b"]);
});
