import { useEffect, useState } from "react";
import { MOCK_RESIDENCY } from "../api/residency";
import { B02Card } from "../components/B02Card";
import styles from "../components/B02Card.module.css";

type MockKey = keyof typeof MOCK_RESIDENCY;

function mockFromUrl(): MockKey | null {
  // 仅开发环境：/b02?mock=before|pending|issued 用联调包样例看三种状态。
  if (!import.meta.env.DEV) return null;
  const v = new URLSearchParams(window.location.search).get("mock");
  return v === "before" || v === "pending" || v === "issued" ? v : null;
}

export function B02Page() {
  const [mock, setMock] = useState<MockKey | null>(mockFromUrl);

  useEffect(() => {
    document.title = "ZRent B02 入住凭证";
  }, []);

  if (!mock) return <B02Card />;

  return (
    <B02Card fixed={MOCK_RESIDENCY[mock]}>
      <details className={styles.dev} open>
        <summary>样例状态（仅开发环境）</summary>
        <div className={styles.devButtons}>
          {(["before", "pending", "issued"] as const).map((k) => (
            <button
              key={k}
              type="button"
              aria-pressed={mock === k}
              onClick={() => {
                window.history.replaceState(null, "", `/b02?mock=${k}`);
                setMock(k);
              }}
            >
              {k === "before" ? "等待物业确认入住" : k === "pending" ? "入住已确认，待签发" : "居住凭证已签发"}
            </button>
          ))}
        </div>
      </details>
    </B02Card>
  );
}
