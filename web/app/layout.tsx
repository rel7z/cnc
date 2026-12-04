import "./globals.css";
export const metadata={title:"Internet Map"};
export default function Layout({children}:{children:React.ReactNode}) {
  return <html lang="en"><body>
    <nav aria-label="App switcher" style={{display:"flex",justifyContent:"flex-end",padding:"8px 24px",background:"#101820",borderBottom:"1px solid #25343f"}}>
      <a href="/api/apps/cnc" style={{color:"#9dddc3",fontSize:13,textDecoration:"none"}}>← CNC Dashboard</a>
    </nav>
    {children}
  </body></html>;
}
