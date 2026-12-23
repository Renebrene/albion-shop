import globals from "globals";

export default [
  {
    files: ["web/**/*.js"],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: "module",
      globals: { ...globals.browser },
    },
    rules: {
      "no-undef": "error",
      "no-unused-vars": ["error", { args: "none", caughtErrors: "none" }],
      "no-unreachable": "error",
      "no-dupe-keys": "error",
      "no-redeclare": "error",
      "no-cond-assign": ["error", "except-parens"],
      "no-empty": ["error", { allowEmptyCatch: true }],
      "no-fallthrough": "error",
      "no-self-assign": "error",
      "no-var": "error",
      "no-constant-condition": ["error", { checkLoops: false }],
      eqeqeq: ["warn", "smart"],
      "prefer-const": ["warn", { destructuring: "all" }],
    },
  },
  {
    files: ["tests/e2e/**/*.js", "eslint.config.mjs"],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: "module",
      globals: { ...globals.node },
    },
  },
];
