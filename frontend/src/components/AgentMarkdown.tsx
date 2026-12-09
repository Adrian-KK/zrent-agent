// Renders Agent replies as GitHub-flavored Markdown. Raw HTML stays disabled (react-markdown default).
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { text } from "../i18n";
import styles from "./Workspace.module.css";

function isExternal(href: string): boolean {
  try {
    return new URL(href, window.location.href).origin !== window.location.origin;
  } catch {
    return false;
  }
}

const components: Components = {
  a({ node: _node, href, children, ...rest }) {
    if (href && isExternal(href)) {
      return <a {...rest} href={href} target="_blank" rel="noreferrer"
        title={rest.title || text("Opens in a new tab", "在新标签页打开")}>{children}</a>;
    }
    return <a {...rest} href={href}>{children}</a>;
  },
  table({ node: _node, children, ...rest }) {
    return <div className={styles.markdownTable}><table {...rest}>{children}</table></div>;
  },
};

export function AgentMarkdown({ text }: { text: string }) {
  return (
    <div className={styles.markdown} dir="auto">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>{text}</ReactMarkdown>
    </div>
  );
}
