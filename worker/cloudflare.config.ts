import { bindings, defineConfig } from "cf/config";

export default defineConfig({
  worker: {
    name: "secret-santa",
    compatibilityDate: "2026-12-01",
    entrypoint: "./src/index.js",
    env: {
      YEAR: bindings.text("2026"),
      KID_BUDGET: bindings.text("30"),
      ADULT_BUDGET: bindings.text("100"),
      VAULT: bindings.text("Secret Santa"),
      DB: bindings.d1({ name: "secret-santa", id: "d3e79c79-f304-42a7-a297-0402d1786238" }),
      ADMIN_TOKEN: bindings.secret(),
    },
  },
});