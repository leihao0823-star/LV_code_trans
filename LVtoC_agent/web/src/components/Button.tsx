import type { ButtonHTMLAttributes, ReactNode } from "react";
import type { JSX } from "react";

export type ButtonVariant =
  | "primary"
  | "secondary"
  | "danger"
  | "ghost";

interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  busy?: boolean;
  children: ReactNode;
}

const VARIANT_CLASS: Record<ButtonVariant, string> = {
  primary: "wb-button wb-button-primary",
  secondary: "wb-button wb-button-secondary",
  danger: "wb-button wb-button-danger",
  ghost: "wb-button wb-button-ghost",
};

export function Button({
  variant = "secondary",
  busy = false,
  children,
  disabled,
  type = "button",
  className,
  ...rest
}: ButtonProps): JSX.Element {
  return (
    <button
      type={type}
      className={[VARIANT_CLASS[variant], className].filter(Boolean).join(" ")}
      disabled={disabled === true || busy}
      aria-busy={busy || undefined}
      {...rest}
    >
      {children}
    </button>
  );
}
