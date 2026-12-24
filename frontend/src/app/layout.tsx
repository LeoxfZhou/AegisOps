import "./globals.css";
export const metadata = {
  title: "AegisOps War Room",
  description: "服务遥测、事件诊断与人工审批",
};
export default function Layout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN">
      <body>{children}</body>
    </html>
  );
}
