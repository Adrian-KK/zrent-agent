import React from "react";
import { createRoot } from "react-dom/client";
import { C03Page } from "./pages/C03Page";
import "./global.css";

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <main className="shell">
      <C03Page />
    </main>
  </React.StrictMode>,
);
