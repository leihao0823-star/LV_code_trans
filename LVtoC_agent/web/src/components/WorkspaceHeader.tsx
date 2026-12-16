import type { JSX, ReactNode } from "react";

export function WorkspaceHeader({ title, location, children }: {
  title: string; location?: ReactNode; children?: ReactNode;
}): JSX.Element {
  return <header className="wb-main-header">
    {location && <div className="wb-location">{location}<span aria-hidden>/</span></div>}
    <h1 className="wb-main-title" title={title}>{title}</h1>
    {children}
  </header>;
}
