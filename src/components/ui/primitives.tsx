import { DialogButton, type GamepadEvent } from "@decky/ui";
import type { CSSProperties, ReactNode } from "react";
import { FaCheckCircle, FaSyncAlt } from "react-icons/fa";
import { TONE_COLORS, TONE_LABELS, UI_CSS } from "./theme";

// SFF: primitives 重写为上游观感（mdl-* 类 + 焦点环），去掉 provider/quota 组件。

export function UiStyles() {
  return <style>{UI_CSS}</style>;
}

export function Tag({ children, color, style }: { children: ReactNode; color?: string; style?: CSSProperties }) {
  return (
    <span className="mdl-tag" style={color ? { color, background: `${color}26`, ...style } : style}>
      {children}
    </span>
  );
}

export function ToneTag({ tone, label }: { tone: string; label?: string }) {
  const color = TONE_COLORS[tone] ?? "#8b929a";
  return (
    <Tag color={color}>
      {tone === "running" ? <FaSyncAlt className="mdl-spin" size={9} /> : null}
      {label ?? TONE_LABELS[tone] ?? tone}
    </Tag>
  );
}

export function Chip({ label, count, selected = false, onClick }: {
  label: ReactNode; count?: number; selected?: boolean; onClick: () => void;
}) {
  return (
    <DialogButton className={`mdl-btn mdl-chip${selected ? " on" : ""}`} noFocusRing onClick={onClick}>
      {label}
      {count !== undefined ? <span style={{ opacity: 0.7, fontSize: "12px" }}>{count}</span> : null}
    </DialogButton>
  );
}

export function ActionButton({ children, onClick, variant, disabled = false, style, onOptionsButton }: {
  children: ReactNode; onClick: (e: MouseEvent) => void; variant?: "primary" | "danger";
  disabled?: boolean; style?: CSSProperties; onOptionsButton?: (e: GamepadEvent) => void;
}) {
  return (
    <DialogButton
      className={`mdl-btn mdl-action${variant ? ` ${variant}` : ""}${disabled ? " disabled" : ""}`}
      noFocusRing
      disabled={disabled}
      onClick={(e) => { if (!disabled) onClick(e); }}
      onOptionsButton={onOptionsButton}
      style={style}
    >
      {children}
    </DialogButton>
  );
}

export function SectionTitle({ children, aside }: { children: ReactNode; aside?: ReactNode }) {
  return (
    <div style={{ display: "flex", alignItems: "center", gap: "12px", margin: "2px 0 8px" }}>
      <span style={{ fontSize: "13px", fontWeight: 600, letterSpacing: "0.6px", textTransform: "uppercase", color: "#8b929a" }}>
        {children}
      </span>
      <span style={{ flex: 1, height: 1, background: "rgba(255,255,255,0.08)" }} />
      {aside}
    </div>
  );
}

export function StatTile({ label, value, color, icon }: { label: string; value: ReactNode; color?: string; icon?: ReactNode }) {
  return (
    <div style={{ padding: "8px 12px", borderRadius: 8, background: "rgba(255,255,255,0.05)", minWidth: 0 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: "11px", color: "#8b929a", whiteSpace: "nowrap" }}>{icon}{label}</div>
      <div style={{ fontSize: "20px", fontWeight: 600, color: color ?? "#ffffff", overflowWrap: "anywhere" }}>{value}</div>
    </div>
  );
}

export function EmptyState({ icon, title, body }: { icon?: ReactNode; title: string; body?: string }) {
  return (
    <div style={{ display: "grid", justifyItems: "center", gap: 8, padding: "32px 16px", textAlign: "center", color: "#8b929a" }}>
      {icon ? <div style={{ fontSize: "30px", opacity: 0.7 }}>{icon}</div> : null}
      <div style={{ fontSize: "15px", color: "#dfe3e6" }}>{title}</div>
      {body ? <div style={{ fontSize: "12px", maxWidth: 360 }}>{body}</div> : null}
    </div>
  );
}

export function OptionCard({ title, description, icon, selected, onClick }: {
  title: ReactNode; description?: ReactNode; icon?: ReactNode; selected: boolean; onClick: () => void;
}) {
  return (
    <DialogButton className={`mdl-btn mdl-option${selected ? " on" : ""}`} noFocusRing onClick={onClick}>
      <div style={{ display: "flex", alignItems: "center", gap: 8, fontSize: "14px", fontWeight: 600 }}>
        {icon}
        <span style={{ flex: 1, minWidth: 0 }}>{title}</span>
        {selected ? <FaCheckCircle color="#1a9fff" /> : null}
      </div>
      {description ? <div className="mdl-muted" style={{ fontSize: "12px", lineHeight: 1.35 }}>{description}</div> : null}
    </DialogButton>
  );
}

export const Row: React.FC<{ children: ReactNode; style?: CSSProperties }> = ({ children, style }) => (
  <div style={{ display: "flex", flexDirection: "row", gap: 8, alignItems: "center", ...style }}>
    {children}
  </div>
);

export const Column: React.FC<{ children: ReactNode; style?: CSSProperties }> = ({ children, style }) => (
  <div style={{ display: "flex", flexDirection: "column", gap: 8, ...style }}>
    {children}
  </div>
);

export const Muted: React.FC<{ children: ReactNode; style?: CSSProperties }> = ({ children, style }) => (
  <div className="mdl-muted" style={style}>{children}</div>
);
