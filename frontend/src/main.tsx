import React from "react";
import { createRoot } from "react-dom/client";
import { B02Page } from "./pages/B02Page";
import { C03Page } from "./pages/C03Page";
import "./global.css";

// 收入预检用 /verify/<requestId> 或旧的 /c03?requestId=…；入住状态用 /b02。
const isResidencyPage = window.location.pathname.startsWith("/b02");
const Page = isResidencyPage ? B02Page : C03Page;

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <main className={isResidencyPage ? "shell shellB02" : "shell"}>
      <Page />
    </main>
  </React.StrictMode>,
);
