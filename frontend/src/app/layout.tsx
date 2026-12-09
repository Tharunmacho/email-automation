import type { Metadata } from "next";
import "./globals.css";
import "./product.css";
import "./reference.css";
import "./palettes.css";
import "./mapping.css";
import "./ui-fixes.css";
import "./ui-fixes-hr.css";
import "./ui-fixes-jobs.css";
import "./ui-fixes-candidates.css";
import "./ui-fixes-staff.css";
import "./ui-fixes-data.css";

export const metadata: Metadata = {
  title: "PlaceDesk",
  description: "PlaceDesk for candidate sourcing, recruitment operations, and review.",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    // Light is stamped here so the very first paint is light — the theme module
    // only ever moves it to dark, and only when the pill has been pressed
    // before. Without this the document loads themeless and a browser set to
    // dark styles the scrollbars and form controls before hydration lands.
    <html
      lang="en"
      data-theme="light"
      style={{ colorScheme: "light" }}
      className="h-full antialiased"
    >
      <head>
        <link rel="preconnect" href="https://api.fontshare.com" />
        <link rel="preconnect" href="https://cdn.fontshare.com" crossOrigin="anonymous" />
        <link
          rel="stylesheet"
          href="https://api.fontshare.com/v2/css?f[]=satoshi@1,2&display=swap"
        />
      </head>
      {/* The shell owns its own layout now — a flex body would fight the fixed
          header and rail it lays out for itself. */}
      <body className="min-h-full">{children}</body>
    </html>
  );
}
