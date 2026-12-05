/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./backend/templates/**/*.html",
    "./backend/apps/**/templates/**/*.html",
    "./backend/static/js/**/*.js",
    "./backend/apps/**/*.py",
  ],
  darkMode: "class",
  theme: {
    extend: {
      fontFamily: {
        sans: ["Inter", "ui-sans-serif", "system-ui", "-apple-system", "Segoe UI", "Roboto", "sans-serif"],
        mono: ["JetBrains Mono", "ui-monospace", "SFMono-Regular", "Consolas", "monospace"],
      },
      colors: {
        brand: {
          50: "#eef6ff", 100: "#d9eaff", 200: "#bcdbff", 300: "#8ec4ff", 400: "#59a3ff",
          500: "#337fff", 600: "#1b5ff5", 700: "#144ae1", 800: "#173db6", 900: "#19388f",
        },
      },
    },
  },
  plugins: [require("@tailwindcss/forms")],
};
