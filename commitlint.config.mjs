const legacyCommitSubjects = new Set([
  "fix test dependency compatibility",
  "document conventional commits and add commitlint",
]);

export default {
  extends: ["@commitlint/config-conventional"],
  ignores: [(message) => legacyCommitSubjects.has(message.split("\n", 1)[0])],
};
