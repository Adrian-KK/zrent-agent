import { flowLabel } from "../flowLabels";
import { useLocale } from "../i18n";
import { useState } from "react";
import { MOCK_RESIDENCY } from "../api/residency";
import { B02Card } from "../components/B02Card";
import styles from "../components/C03Card.module.css";

type MockKey = keyof typeof MOCK_RESIDENCY;

function mockFromUrl(): MockKey | null {
  // 仅开发环境：/b02?mock=before|pending|issued 用联调包样例看三种状态。
  if (!import.meta.env.DEV) return null;
  const v = new URLSearchParams(window.location.search).get("mock");
  return v === "before" || v === "pending" || v === "issued" ? v : null;
}

export function B02Page() {
  useLocale();
  const [mock, setMock] = useState<MockKey | null>(mockFromUrl);

  if (!mock) return <B02Card />;

  return (
    <B02Card fixed={MOCK_RESIDENCY[mock]}>
      <details className={styles.dev} open>
        <summary>{flowLabel("样例状态（仅开发环境）")}</summary>
        <div className={styles.devButtons}>
          {(["before", "pending", "issued"] as const).map((k) => (
            <button
              key={k}
              type="button"
              onClick={() => {
                window.history.replaceState(null, "", `/b02?mock=${k}`);
                setMock(k);
              }}
            >
              {k === "before" ? flowLabel("等待物业确认入住") : k === "pending" ? flowLabel("入住已确认，待签发") : flowLabel("居住凭证已签发")}
            </button>
          ))}
        </div>
      </details>
    </B02Card>
  );
}
