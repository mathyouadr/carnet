// Google-Docs-style anonymous names (pure: no browser globals, testable under node).
export const ANIMALS: [string, string][] = [
  ["Otter", "Loutre"], ["Capybara", "Capybara"], ["Fox", "Renard"], ["Panda", "Panda"], ["Koala", "Koala"],
  ["Penguin", "Pingouin"], ["Hedgehog", "Hérisson"], ["Owl", "Hibou"], ["Dolphin", "Dauphin"], ["Llama", "Lama"],
  ["Squirrel", "Écureuil"], ["Raccoon", "Raton laveur"], ["Turtle", "Tortue"], ["Rabbit", "Lapin"], ["Wolf", "Loup"],
  ["Lynx", "Lynx"], ["Badger", "Blaireau"], ["Beaver", "Castor"], ["Chameleon", "Caméléon"], ["Axolotl", "Axolotl"],
  ["Platypus", "Ornithorynque"], ["Walrus", "Morse"], ["Flamingo", "Flamant"], ["Kangaroo", "Kangourou"],
  ["Narwhal", "Narval"], ["Sloth", "Paresseux"], ["Tiger", "Tigre"], ["Giraffe", "Girafe"], ["Zebra", "Zèbre"],
  ["Hamster", "Hamster"], ["Quokka", "Quokka"], ["Pelican", "Pélican"],
];

/** "Anonymous Otter" / "Loutre anonyme" for an animal index. */
export function anonName(i: number, lang: "fr" | "en"): string {
  const [en, fr] = ANIMALS[((i % ANIMALS.length) + ANIMALS.length) % ANIMALS.length];
  return lang === "fr" ? `${fr} anonyme` : `Anonymous ${en}`;
}

