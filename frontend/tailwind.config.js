/** @type {import('tailwindcss').Config} */
export default {
  content: ["./index.html", "./src/**/*.{js,ts,jsx,tsx}"],
  theme: {
    extend: {
      colors: {
        bg: {
          DEFAULT: "#0b0c0f",
          panel: "#131519",
          raised: "#1a1d23",
          border: "#22262e",
        },
        up: "#26a69a",
        down: "#ef5350",
        accent: "#f0b90b",
        text: {
          DEFAULT: "#e6e8eb",
          dim: "#8b93a1",
          faint: "#5c6470",
        },
      },
      fontFamily: {
        mono: ["ui-monospace", "SFMono-Regular", "Menlo", "monospace"],
      },
    },
  },
  plugins: [],
};
