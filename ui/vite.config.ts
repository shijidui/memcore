import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import path from "node:path";

export default defineConfig({
  base: "/static/",
  plugins: [
    react(),
    tailwindcss(),
    {
      name: "memcore-static-html",
      transformIndexHtml(html) {
        return html
          .replace(/\s+crossorigin(?:="[^"]*")?/g, "")
          .replace(/<script\s+type="module"\s+src="\/static\/app\.js"><\/script>/, '<script src="/static/app.js" type="module"></script>');
      },
    },
  ],
  build: {
    outDir: path.resolve(__dirname, "../src/memcore/ui/static"),
    emptyOutDir: true,
    sourcemap: false,
    cssCodeSplit: false,
    assetsInlineLimit: 0,
    modulePreload: false,
    rollupOptions: {
      output: {
        format: "es",
        inlineDynamicImports: true,
        entryFileNames: "app.js",
        assetFileNames: (assetInfo) => {
          const name = assetInfo.names?.[0] ?? "";
          return name.endsWith(".css") ? "styles.css" : "[name][extname]";
        },
      },
    },
  },
});
