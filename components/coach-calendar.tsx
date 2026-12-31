"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode, RefObject } from "react";

import {
  buildCalendarWeeks,
  type CalendarDayItems,
  calendarDateRange,
  derivedWorkoutStatus,
  groupCalendarItemsByDay,
  monthLabel,
} from "../lib/calendar-view";
import { workoutVisualFamily } from "../lib/calendar-workout-visuals";
import { loadCalendar, resolvePlannedWorkout } from "../lib/coach-api";
import type {
  CalendarActivity,
  CalendarPlannedWorkout,
  CalendarResponse,
} from "../lib/schemas";
import { siteConfig } from "../lib/site";
import type { BrowserTokenResponse } from "../lib/types";
import { useAthleteProfile } from "../lib/use-athlete-profile";
import { useBrowserSession } from "../lib/use-browser-session";

import { AccountMenuButton } from "./account-menu";
import { CalendarLegend } from "./calendar-legend";
import styles from "./coach-calendar.module.css";
import { trapDrawerFocus } from "./drawer-focus-trap";
import { ProfileDrawer } from "./profile-drawer";

const WEEKDAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const MAX_CHIPS_PER_DAY = 3;
const EMPTY_DAY: CalendarDayItems = { planned: [], activities: [] };

function localTodayIso(): string {
  // en-CA formats as YYYY-MM-DD in the viewer's local timezone, so "today"
  // matches the athlete's wall clock rather than UTC. Built per call on
  // purpose: it runs once per mount (useMemo), and a module-level formatter
  // would freeze the timezone at load.
  // react-doctor-disable-next-line react-doctor/js-hoist-intl
  return new Intl.DateTimeFormat("en-CA").format(new Date());
}

const LONG_DAY_FORMAT = new Intl.DateTimeFormat("en-US", {
  weekday: "long",
  month: "long",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
});

function longDayLabel(iso: string): string {
  return LONG_DAY_FORMAT.format(new Date(`${iso}T00:00:00Z`));
}

function formatMinutes(totalMinutes: number): string {
  // Round before splitting so fractional inputs (e.g. 119.5) can't produce
  // "1h 60m" from an independent floor/round of hours and minutes.
  const roundedMinutes = Math.round(totalMinutes);
  const hours = Math.floor(roundedMinutes / 60);
  const minutes = roundedMinutes % 60;
  if (hours === 0) return `${minutes}m`;
  return minutes === 0 ? `${hours}h` : `${hours}h ${minutes}m`;
}

function formatDistance(meters: number): string {
  return `${(meters / 1000).toFixed(1)} km`;
}

function workoutTypeLabel(workoutType: string): string {
  return workoutType.replaceAll("_", " ");
}

function definedNumber(value: number | null | undefined): value is number {
  return value !== null && value !== undefined;
}

/**
 * The active plan's per-week fueling focus (issue #53). Every planned workout in
 * a plan-week carries the same string, so the first non-empty one represents the
 * week; returns "" when no active-plan workout in the week has a focus.
 */
function weekNutritionFocus(
  week: string[],
  byDay: Map<string, CalendarDayItems>,
): string {
  for (const dayIso of week) {
    for (const workout of byDay.get(dayIso)?.planned ?? []) {
      const focus = workout.nutrition_focus?.trim();
      if (focus) return focus;
    }
  }
  return "";
}

function plannedWorkoutPills(
  workout: CalendarPlannedWorkout,
  status: string,
): string[] {
  const pills = [workout.sport, workoutTypeLabel(workout.workout_type), status];
  if (definedNumber(workout.target_duration_minutes)) {
    pills.push(formatMinutes(workout.target_duration_minutes));
  }
  if (definedNumber(workout.target_tss)) {
    pills.push(`${Math.round(workout.target_tss)} TSS`);
  }
  if (definedNumber(workout.target_distance_meters)) {
    pills.push(formatDistance(workout.target_distance_meters));
  }
  return pills;
}

function activityPills(activity: CalendarActivity): string[] {
  const pills: string[] = [];
  if (definedNumber(activity.duration_seconds)) {
    pills.push(formatMinutes(activity.duration_seconds / 60));
  }
  if (definedNumber(activity.distance_meters)) {
    pills.push(formatDistance(activity.distance_meters));
  }
  if (definedNumber(activity.tss)) {
    pills.push(`${Math.round(activity.tss)} TSS`);
  }
  if (definedNumber(activity.avg_hr_bpm)) {
    pills.push(`${activity.avg_hr_bpm} bpm`);
  }
  if (definedNumber(activity.rpe)) {
    pills.push(`RPE ${activity.rpe}`);
  }
  return pills;
}

function plannedChipLabel(
  workout: CalendarPlannedWorkout,
  status?: string,
): string {
  const base = `${workout.sport}: ${workout.title}`;
  return status === undefined
    ? base
    : `${base} · ${workoutTypeLabel(workout.workout_type)} · ${status}`;
}

function activityChipLabel(activity: CalendarActivity): string {
  const duration =
    activity.duration_seconds !== null &&
    activity.duration_seconds !== undefined
      ? ` · ${formatMinutes(activity.duration_seconds / 60)}`
      : "";
  return `Recorded ${activity.sport}${duration}`;
}

function plannedStatusMarker(status: string): string {
  switch (status) {
    case "completed":
      return "✓";
    case "skipped":
      return "×";
    case "modified":
      return "△";
    case "unconfirmed":
      return "?";
    default:
      return "○";
  }
}

function dayCellAriaLabel(dayIso: string, items: CalendarDayItems): string {
  const plannedCount = items.planned.length;
  const activityCount = items.activities.length;
  const plannedLabel = `${plannedCount} planned workout${plannedCount === 1 ? "" : "s"}`;
  const activityLabel = `${activityCount} recorded activit${activityCount === 1 ? "y" : "ies"}`;
  return `${longDayLabel(dayIso)}. ${plannedLabel}. ${activityLabel}.`;
}

export function CoachCalendar(): ReactNode {
  const session = useBrowserSession();
  if (session.loading) {
    return (
      <main className={styles.landingWrap}>
        <section className={styles.statusBanner}>
          <p className={styles.meta}>Checking your browser session…</p>
        </section>
      </main>
    );
  }
  if (session.token === null) {
    return <LoggedOutCalendar />;
  }
  return <SignedInCalendar token={session.token} />;
}

function LoggedOutCalendar(): ReactNode {
  return (
    <main className={styles.landingWrap}>
      <section className={styles.landingCard}>
        <p className={styles.eyebrow}>Training calendar</p>
        <h1 className={styles.landingTitle}>
          See your plan and training history at a glance.
        </h1>
        <p className={styles.landingText}>
          Sign in to view your planned workouts and recorded sessions for the
          past six weeks and the eight weeks ahead.
        </p>
        <Link
          className={styles.primaryButton}
          href="/login?return_to=/calendar"
        >
          Continue with magic link
        </Link>
      </section>
    </main>
  );
}

function SignedInCalendar({
  token,
}: Readonly<{ token: BrowserTokenResponse }>): ReactNode {
  const athleteProfile = useAthleteProfile(token);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const todayIso = useMemo(() => localTodayIso(), []);
  const range = useMemo(() => calendarDateRange(todayIso), [todayIso]);
  const calendarQuery = useQuery<CalendarResponse, Error>({
    queryKey: ["calendar", token.user_id, range.start, range.end],
    queryFn: ({ signal }) =>
      loadCalendar(range.start, range.end, fetch, signal),
  });
  const [selectedDay, setSelectedDay] = useState<string | null>(null);
  // Stable identity so the detail panel's focus/Escape effect doesn't re-run
  // (and re-steal focus) whenever this component re-renders.
  const closeDetail = useCallback(() => setSelectedDay(null), []);

  async function openDrawer(): Promise<void> {
    setDrawerOpen(true);
    await athleteProfile.ensureLoaded();
  }

  const weeks = useMemo(
    () => buildCalendarWeeks(range.start, range.end),
    [range],
  );
  const byDay = useMemo(
    () =>
      calendarQuery.data === undefined
        ? new Map<string, CalendarDayItems>()
        : groupCalendarItemsByDay(calendarQuery.data),
    [calendarQuery.data],
  );

  return (
    <main className={styles.page}>
      <div className={styles.shell}>
        <div className={styles.frame}>
          <header className={styles.topbar}>
            <div className={styles.brandBlock}>
              <p className={styles.brand}>{siteConfig.appName}</p>
              <span className={styles.meta}>Training calendar</span>
            </div>
            <div className={styles.topbarActions}>
              <Link
                className={styles.navButton}
                data-testid="calendar-open-chat"
                href="/"
              >
                Back to chat
              </Link>
              {/* The calendar has no loaded transcript, so it omits Export JSONL. */}
              <AccountMenuButton
                onOpenProfile={() => {
                  void openDrawer();
                }}
                profile={athleteProfile.profile}
              />
            </div>
          </header>
          <div className={styles.gridHeader}>
            <CalendarLegend />
            <div className={styles.weekdayRow}>
              {WEEKDAY_LABELS.map((label) => (
                <span className={styles.weekdayCell} key={label}>
                  {label}
                </span>
              ))}
            </div>
          </div>
          <CalendarBody
            byDay={byDay}
            error={calendarQuery.isError ? calendarQuery.error.message : null}
            loading={calendarQuery.isPending}
            onRetry={() => void calendarQuery.refetch()}
            onSelectDay={setSelectedDay}
            todayIso={todayIso}
            weeks={weeks}
          />
        </div>
      </div>
      {selectedDay !== null ? (
        <DayDetailPanel
          dayIso={selectedDay}
          items={byDay.get(selectedDay) ?? EMPTY_DAY}
          onClose={closeDetail}
          todayIso={todayIso}
        />
      ) : null}
      <ProfileDrawer
        onClose={() => setDrawerOpen(false)}
        onSave={() => {
          void athleteProfile.save();
        }}
        open={drawerOpen}
        profile={athleteProfile.profile}
        saving={athleteProfile.saving}
        setProfile={athleteProfile.setProfile}
        status={athleteProfile.status}
        userId={token.user_id}
      />
    </main>
  );
}

function CalendarBody({
  weeks,
  byDay,
  todayIso,
  loading,
  error,
  onRetry,
  onSelectDay,
}: Readonly<{
  weeks: string[][];
  byDay: Map<string, CalendarDayItems>;
  todayIso: string;
  loading: boolean;
  error: string | null;
  onRetry: () => void;
  onSelectDay: (_dayIso: string) => void;
}>): ReactNode {
  const todayCellRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (loading) return;
    const todayCell = todayCellRef.current;
    if (todayCell !== null && typeof todayCell.scrollIntoView === "function") {
      todayCell.scrollIntoView({ block: "center" });
    }
  }, [loading]);

  if (loading) {
    return (
      <div className={styles.statusBanner}>
        <p className={styles.meta}>Loading your training calendar…</p>
      </div>
    );
  }
  if (error !== null) {
    return (
      <div className={styles.statusBanner}>
        <p className={styles.meta}>{error}</p>
        <button className={styles.drawerClose} onClick={onRetry} type="button">
          Retry
        </button>
      </div>
    );
  }

  return (
    <div className={styles.calendarScroll} data-testid="calendar-grid">
      {weeks.map((week, weekIndex) => {
        const monday = week[0] ?? "";
        const previousMonday = weeks[weekIndex - 1]?.[0];
        const startsNewMonth =
          previousMonday === undefined ||
          monthLabel(previousMonday) !== monthLabel(monday);
        const nutritionFocus = weekNutritionFocus(week, byDay);
        return (
          <div key={monday}>
            {startsNewMonth ? (
              <h2 className={styles.monthRow}>{monthLabel(monday)}</h2>
            ) : null}
            {nutritionFocus !== "" ? (
              <p className={styles.weekNutrition}>
                <span className={styles.weekNutritionLabel}>Fuel</span>
                <span>{nutritionFocus}</span>
              </p>
            ) : null}
            <div className={styles.weekRow}>
              {week.map((dayIso) => (
                <DayCell
                  dayIso={dayIso}
                  items={byDay.get(dayIso) ?? EMPTY_DAY}
                  key={dayIso}
                  onSelect={onSelectDay}
                  todayIso={todayIso}
                  todayRef={dayIso === todayIso ? todayCellRef : null}
                />
              ))}
            </div>
          </div>
        );
      })}
    </div>
  );
}

function DayCell({
  dayIso,
  items,
  todayIso,
  todayRef,
  onSelect,
}: Readonly<{
  dayIso: string;
  items: CalendarDayItems;
  todayIso: string;
  todayRef: RefObject<HTMLButtonElement | null> | null;
  onSelect: (_dayIso: string) => void;
}>): ReactNode {
  const isToday = dayIso === todayIso;
  const isPast = dayIso < todayIso;
  const cellClass = [
    styles.dayCell,
    isToday ? styles.dayToday : "",
    isPast && !isToday ? styles.dayPast : "",
  ]
    .filter((name) => name.length > 0)
    .join(" ");

  const chips: ReactNode[] = [
    ...items.planned.map((workout) => {
      const status = derivedWorkoutStatus(workout, todayIso);
      return (
        <span
          className={`${styles.chip} ${styles.chipPlanned} ${styles.workoutVisual}`}
          data-entry-kind="planned"
          data-status={status}
          data-testid="calendar-chip-planned"
          data-workout-family={workoutVisualFamily(workout.workout_type)}
          key={`planned-${workout.id}`}
          title={plannedChipLabel(workout, status)}
        >
          <span aria-hidden="true" className={styles.chipMarker}>
            {plannedStatusMarker(status)}
          </span>
          <span className={styles.chipLabel}>{plannedChipLabel(workout)}</span>
        </span>
      );
    }),
    ...items.activities.map((activity) => (
      <span
        className={`${styles.chip} ${styles.chipActivity}`}
        data-entry-kind="recorded"
        data-testid="calendar-chip-activity"
        key={`activity-${activity.id}`}
        title={activityChipLabel(activity)}
      >
        <span aria-hidden="true" className={styles.chipMarker}>
          ●
        </span>
        <span className={styles.chipLabel}>{activityChipLabel(activity)}</span>
      </span>
    )),
  ];
  const hiddenCount = chips.length - MAX_CHIPS_PER_DAY;

  return (
    <button
      aria-label={dayCellAriaLabel(dayIso, items)}
      className={cellClass}
      data-date={dayIso}
      data-testid="calendar-day"
      data-today={isToday ? "true" : undefined}
      onClick={() => onSelect(dayIso)}
      ref={todayRef}
      type="button"
    >
      <span className={styles.dayNumber}>
        {Number(dayIso.slice(8))}
        {isToday ? <span className={styles.todayLabel}>Today</span> : null}
      </span>
      <span className={styles.chipList}>
        {chips.slice(0, MAX_CHIPS_PER_DAY)}
        {hiddenCount > 0 ? (
          <span className={styles.moreCount}>+{hiddenCount} more</span>
        ) : null}
      </span>
    </button>
  );
}

function DayDetailPanel({
  dayIso,
  items,
  onClose,
  todayIso,
}: Readonly<{
  dayIso: string;
  items: CalendarDayItems;
  onClose: () => void;
  todayIso: string;
}>): ReactNode {
  const isEmpty = items.planned.length === 0 && items.activities.length === 0;
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  const panelRef = useRef<HTMLElement | null>(null);

  // Modal behavior: move focus into the dialog on open, keep Tab inside it,
  // close on Escape, and hand focus back to the triggering day cell when the
  // panel unmounts.
  useEffect(() => {
    const previouslyFocused =
      document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
    closeButtonRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key === "Escape") onClose();
      if (event.key === "Tab") trapDrawerFocus(event, panelRef.current);
    };
    document.addEventListener("keydown", onKeyDown);
    return (): void => {
      document.removeEventListener("keydown", onKeyDown);
      previouslyFocused?.focus();
    };
  }, [onClose]);

  return (
    <div
      className={styles.drawerBackdrop}
      onClick={onClose}
      role="presentation"
    >
      <aside
        aria-label={`Details for ${longDayLabel(dayIso)}`}
        aria-modal="true"
        className={styles.drawer}
        data-testid="calendar-day-detail"
        onClick={(event) => event.stopPropagation()}
        ref={panelRef}
        // Focus moves in on open, Tab is trapped by trapDrawerFocus, Escape
        // closes and focus returns to the day cell, so this already behaves as
        // a modal. A native <dialog> rewrite is out of scope for #444.
        // react-doctor-disable-next-line react-doctor/prefer-html-dialog
        role="dialog"
      >
        <div className={styles.drawerHeader}>
          <div>
            <h2 className={styles.drawerTitle}>{longDayLabel(dayIso)}</h2>
            <p className={styles.drawerText}>
              Planned workouts and recorded sessions for this day.
            </p>
          </div>
          <button
            className={styles.drawerClose}
            data-testid="calendar-detail-close"
            onClick={onClose}
            ref={closeButtonRef}
            type="button"
          >
            Close
          </button>
        </div>

        {isEmpty ? (
          <p className={styles.emptyDetail}>
            Nothing planned or recorded for this day.
          </p>
        ) : null}

        {items.planned.length > 0 ? (
          <section className={styles.detailSection}>
            <h3 className={styles.detailHeading}>Planned</h3>
            {items.planned.map((workout) => (
              <PlannedWorkoutDetail
                key={workout.id}
                todayIso={todayIso}
                workout={workout}
              />
            ))}
          </section>
        ) : null}

        {items.activities.length > 0 ? (
          <section className={styles.detailSection}>
            <h3 className={styles.detailHeading}>Recorded</h3>
            {items.activities.map((activity) => (
              <ActivityDetail activity={activity} key={activity.id} />
            ))}
          </section>
        ) : null}
      </aside>
    </div>
  );
}

function PlannedWorkoutDetail({
  workout,
  todayIso,
}: Readonly<{
  workout: CalendarPlannedWorkout;
  todayIso: string;
}>): ReactNode {
  const queryClient = useQueryClient();
  const [resolveError, setResolveError] = useState<string | null>(null);
  const resolveMutation = useMutation({
    mutationFn: (outcome: "completed" | "skipped") =>
      resolvePlannedWorkout(workout.id, outcome),
    onMutate: () => setResolveError(null),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["calendar"] }),
    onError: (error: Error) => setResolveError(error.message),
  });
  const status = derivedWorkoutStatus(workout, todayIso);

  return (
    <article
      className={`${styles.detailItem} ${styles.detailItemPlanned} ${styles.workoutVisual}`}
      data-workout-family={workoutVisualFamily(workout.workout_type)}
    >
      <h4 className={styles.detailItemTitle}>{workout.title}</h4>
      <div className={styles.detailMetaRow}>
        {plannedWorkoutPills(workout, status).map((pill) => (
          <span
            className={
              pill === "unconfirmed"
                ? `${styles.detailPill} ${styles.pillUnconfirmed}`
                : styles.detailPill
            }
            key={pill}
          >
            {pill}
          </span>
        ))}
      </div>
      {typeof workout.description === "string" &&
      workout.description.length > 0 ? (
        <p className={styles.detailNotes}>{workout.description}</p>
      ) : null}
      {status === "unconfirmed" ? (
        <div className={styles.resolveRow}>
          <button
            className={styles.resolveButton}
            data-testid="calendar-resolve-completed"
            disabled={resolveMutation.isPending}
            onClick={() => resolveMutation.mutate("completed")}
            type="button"
          >
            ✓ I did it
          </button>
          <button
            className={styles.resolveButton}
            data-testid="calendar-resolve-skipped"
            disabled={resolveMutation.isPending}
            onClick={() => resolveMutation.mutate("skipped")}
            type="button"
          >
            ✗ Skipped it
          </button>
        </div>
      ) : null}
      {resolveError !== null ? (
        <p className={styles.resolveError} role="alert">
          {resolveError}
        </p>
      ) : null}
    </article>
  );
}

function ActivityDetail({
  activity,
}: Readonly<{ activity: CalendarActivity }>): ReactNode {
  return (
    <article className={`${styles.detailItem} ${styles.detailItemActivity}`}>
      <h4 className={styles.detailItemTitle}>{activity.sport}</h4>
      <div className={styles.detailMetaRow}>
        {activityPills(activity).map((pill) => (
          <span className={styles.detailPill} key={pill}>
            {pill}
          </span>
        ))}
      </div>
      {typeof activity.athlete_notes === "string" &&
      activity.athlete_notes.length > 0 ? (
        <p className={styles.detailNotes}>{activity.athlete_notes}</p>
      ) : null}
    </article>
  );
}
