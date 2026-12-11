import "./globals.css";

export const metadata = { title: "next on riscv64" };

export default function RootLayout({ children }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
