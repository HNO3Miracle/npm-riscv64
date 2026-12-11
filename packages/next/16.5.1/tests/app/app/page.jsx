import Counter from "./counter";
import styles from "./page.module.css";

const where = ["risc", "v64"].join("");

export default function Page() {
  return (
    <main>
      <h1 className={styles.title}>{`hello from ${where}`}</h1>
      <Counter />
    </main>
  );
}
