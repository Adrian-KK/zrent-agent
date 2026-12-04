import React from "react";
import { createRoot } from "react-dom/client";
import { B02Page } from "./pages/B02Page";
import { C03Page } from "./pages/C03Page";
import { ParkingPage } from "./pages/ParkingPage";
import { PaymentPage } from "./pages/PaymentPage";
import { ReviewsPage } from "./pages/ReviewsPage";
import "./global.css";

interface NavItem {
  href: string;
  label: string;
  match: (pathname: string) => boolean;
}

const NAV_ITEMS: NavItem[] = [
  {
    href: "/c03",
    label: "1. Income Pre-Check",
    match: (p) => p === "/" || p.startsWith("/c03") || p.startsWith("/verify/"),
  },
  {
    href: "/payment",
    label: "2. Rent Payment",
    match: (p) => p.startsWith("/payment"),
  },
  {
    href: "/b02",
    label: "3. Residency",
    match: (p) => p.startsWith("/b02"),
  },
  {
    href: "/parking",
    label: "4. Parking",
    match: (p) => p.startsWith("/parking"),
  },
  {
    href: "/reviews",
    label: "5. Anonymous Reviews",
    match: (p) => p.startsWith("/reviews"),
  },
];

function resolvePage(pathname: string): React.ComponentType {
  if (pathname.startsWith("/b02")) return B02Page;
  if (pathname.startsWith("/payment")) return PaymentPage;
  if (pathname.startsWith("/parking")) return ParkingPage;
  if (pathname.startsWith("/reviews")) return ReviewsPage;
  return C03Page;
}

const pathname = window.location.pathname;
const Page = resolvePage(pathname);

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <nav className="zrent-nav" aria-label="ZRent Stage Two Navigation">
      <div className="zrent-nav-inner">
        <span className="zrent-brand">ZRent</span>
        <div className="zrent-nav-links">
          {NAV_ITEMS.map((item) => (
            <a
              key={item.href}
              href={item.href}
              className={`zrent-nav-link ${item.match(pathname) ? "zrent-nav-link-active" : ""}`}
            >
              {item.label}
            </a>
          ))}
        </div>
      </div>
    </nav>
    <main className="shell">
      <Page />
    </main>
  </React.StrictMode>,
);
