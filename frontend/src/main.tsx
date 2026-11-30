import React from "react";
import { createRoot } from "react-dom/client";
import { B02Page } from "./pages/B02Page";
import { C03Page } from "./pages/C03Page";
import "./global.css";

// 两张卡各有入口：/c03?requestId=…，/b02。
const Page = window.location.pathname.startsWith("/b02") ? B02Page : C03Page;

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <main className="shell">
      <Page />
    </main>
  </React.StrictMode>,
);
