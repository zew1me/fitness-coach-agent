"use client";

import { useRef, useState } from "react";
import type { ReactNode } from "react";

import type { AthleteProfile } from "../lib/types";
import { isPushSupported, unsubscribeFromPush } from "../lib/web-push";

// Shared chat CSS keeps the account menu styling identical on chat and calendar.
import styles from "./coach-chat.module.css";
import { useNotifications } from "./notifications-provider";
import { ThemeSwitcher } from "./theme-switcher";

function accountLabel(profile: AthleteProfile | null): string {
  if (profile === null) return "Account";
  const displayName = profile.display_name?.trim();
  return displayName ? displayName : "Account";
}

function NotificationMenuItem(): ReactNode {
  const { disable, enabled, permission, requestEnable } = useNotifications();
  if (permission === "unsupported") return null;

  if (permission === "denied") {
    return (
      <button
        className={styles.menuItem}
        disabled
        role="menuitem"
        title="Notifications are blocked in your browser settings"
        type="button"
      >
        Notifications: Blocked
      </button>
    );
  }

  return (
    <button
      aria-checked={enabled}
      className={styles.menuItem}
      onClick={() => {
        if (enabled) {
          disable();
        } else {
          void requestEnable();
        }
      }}
      role="menuitemcheckbox"
      type="button"
    >
      {enabled ? "Notifications: On" : "Notifications: Off"}
    </button>
  );
}

async function submitLogoutWithPushCleanup(
  form: HTMLFormElement,
): Promise<void> {
  const endpoint = await unsubscribeFromPush();
  const input = form.elements.namedItem("push_endpoint");
  if (input instanceof HTMLInputElement && endpoint !== null) {
    input.value = endpoint;
  }
  form.submit();
}

function LogoutMenuForm({
  signingOut,
  onStartSignOut,
}: Readonly<{
  signingOut: boolean;
  onStartSignOut: () => void;
}>): ReactNode {
  return (
    <form
      action="/api/oauth/browser-session/logout"
      className={styles.menuForm}
      method="post"
      onSubmit={(event) => {
        if (!isPushSupported()) return;
        event.preventDefault();
        if (signingOut) return;
        onStartSignOut();
        void submitLogoutWithPushCleanup(event.currentTarget);
      }}
    >
      {/* No data-menu-item: closing the menu on click unmounts this form before the
          browser runs the submit, so Sign out would do nothing. The POST navigates away. */}
      <input name="push_endpoint" type="hidden" value="" />
      <button
        className={styles.menuItem}
        disabled={signingOut}
        role="menuitem"
        type="submit"
      >
        {signingOut ? "Signing out…" : "Sign out"}
      </button>
    </form>
  );
}

function AccountMenu({
  profile,
  onOpenProfile,
  extraItems,
  onMenuItemClick,
  signingOut,
  onStartSignOut,
}: Readonly<{
  profile: AthleteProfile | null;
  onOpenProfile: () => void;
  extraItems: ReactNode | undefined;
  onMenuItemClick: () => void;
  signingOut: boolean;
  onStartSignOut: () => void;
}>): ReactNode {
  return (
    <div
      aria-label="Account"
      className={styles.accountMenu}
      onClick={(event) => {
        const target = event.target;
        if (
          target instanceof HTMLElement &&
          target.closest("[data-menu-item]") !== null
        ) {
          onMenuItemClick();
        }
      }}
      role="menu"
    >
      <div className={styles.accountSummary}>
        <span>Signed in</span>
        <strong>{accountLabel(profile)}</strong>
      </div>
      <div className={styles.menuThemeRow}>
        <ThemeSwitcher />
      </div>
      <NotificationMenuItem />
      <button
        className={styles.menuItem}
        data-menu-item
        disabled={signingOut}
        onClick={onOpenProfile}
        role="menuitem"
        type="button"
      >
        Profile
      </button>
      {extraItems}
      <LogoutMenuForm onStartSignOut={onStartSignOut} signingOut={signingOut} />
    </div>
  );
}

export function AccountMenuButton({
  profile,
  onOpenProfile,
  extraItems,
}: Readonly<{
  profile: AthleteProfile | null;
  onOpenProfile: () => void;
  extraItems?: ReactNode;
}>): ReactNode {
  const [open, setOpen] = useState(false);
  const [signingOut, setSigningOut] = useState(false);
  const signingOutRef = useRef(false);
  const triggerRef = useRef<HTMLButtonElement | null>(null);

  return (
    <div className={styles.accountMenuWrap}>
      <button
        aria-expanded={open}
        aria-haspopup="menu"
        aria-label="Account menu"
        className={styles.accountButton}
        onClick={() => {
          if (!signingOutRef.current) setOpen((prev) => !prev);
        }}
        ref={triggerRef}
        title="Account"
        type="button"
      >
        <svg
          aria-hidden="true"
          className={styles.accountIcon}
          viewBox="0 0 24 24"
        >
          <circle
            cx="12"
            cy="8"
            fill="none"
            r="3.5"
            stroke="currentColor"
            strokeWidth="1.8"
          />
          <path
            d="M5 19.5a7 7 0 0 1 14 0"
            fill="none"
            stroke="currentColor"
            strokeLinecap="round"
            strokeWidth="1.8"
          />
        </svg>
      </button>
      {open ? (
        <AccountMenu
          extraItems={extraItems}
          onMenuItemClick={() => {
            if (!signingOutRef.current) setOpen(false);
          }}
          onOpenProfile={() => {
            if (signingOutRef.current) return;
            setOpen(false);
            triggerRef.current?.focus();
            onOpenProfile();
          }}
          onStartSignOut={() => {
            signingOutRef.current = true;
            setSigningOut(true);
          }}
          profile={profile}
          signingOut={signingOut}
        />
      ) : null}
    </div>
  );
}
