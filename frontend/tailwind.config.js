/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{js,jsx}"],
  theme: {
    extend: {
      colors: {
        ink: "var(--agent-ink)",
        muted: "var(--agent-muted)",
        surface: "var(--agent-surface)",
        panel: "var(--agent-panel)",
        line: "var(--agent-line)",
        tint: "var(--agent-tint)",
        link: "var(--agent-link)",
        primary: "var(--agent-primary)",
      },
    },
  },
  plugins: [],
};
