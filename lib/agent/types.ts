import type { CoachDataChanges } from "../schemas";

export type AthleteProfileContext = {
  biological_sex?: string | null;
  coaching_state: "active" | "calibrating" | "onboarding" | "paused" | string;
  dietary_restrictions?: string[];
  display_name?: string | null;
  hormone_status?: string | null;
  injuries_rehab?: string[];
  nutrition_notes?: string | null;
  primary_sports: string[];
  user_id: string;
  weekly_available_hours?: number | null;
};

export type SportThresholdContext = {
  confidence: string;
  effective_from?: string | null;
  estimation_method?: string | null;
  sport: string;
  lt1_hr_bpm?: number | null;
  lt1_pace_sec_per_km?: number | null;
  lt1_power_watts?: number | null;
  lt2_hr_bpm?: number | null;
  lt2_pace_sec_per_km?: number | null;
  lt2_power_watts?: number | null;
};

export type GoalContext = {
  course_distance_meters?: number | null;
  course_elevation_gain_meters?: number | null;
  goal_type: string;
  id?: string | null;
  priority: number;
  sport?: string | null;
  status: string;
  target_date?: string | null;
  title: string;
  user_id: string;
};

export type LoadSnapshotContext = {
  atl: number;
  ctl: number;
  daily_tss: number;
  snapshot_date: string;
  sport?: string | null;
  tsb: number;
  user_id: string;
};

export type RecoveryLogContext = {
  body_battery?: number | null;
  hrv_ms?: number | null;
  log_date: string;
  resting_hr_bpm?: number | null;
  sleep_score?: number | null;
};

export type HrvHistoryEntry = {
  hrv_ms: number;
  log_date: string;
};

export type ScheduleContext = {
  weekly_pattern: Record<string, unknown>;
};

export type TrainingPlanContext = {
  end_date: string;
  phases: Array<Record<string, unknown>>;
  start_date: string;
  status: string;
  title: string;
};

export type CTLCeilingGuidance = {
  age_bracket: string;
  committed_amateur_ctl: number;
  elite_ctl: number;
  notes: string;
  recovery_week_frequency: string;
  recreational_ctl: number;
};

export type LoadProgressionWeekContext = {
  ctl_change: number;
  kind: "build" | "hold" | "recovery" | string;
  limited_by: "availability" | "target_reached" | null | string;
  projected_ctl: number;
  week: number;
  weekly_tss: number;
};

export type PlanLoadCheckContext = {
  assessment: string;
  maintenance_weekly_tss: number;
  missing_reduced_week: boolean;
  net_ctl_change?: number;
  projected_end_ctl: number;
  unscored_sessions?: number;
  weeks: Array<{
    days?: number;
    planned_tss: number;
    projected_ctl_change: number;
    reduced_week: boolean;
    week: number;
  }>;
};

// Deterministic Load Calibration ramp from get-athlete-summary (#631). Absent
// (null) when the athlete has no CTL snapshot yet.
export type LoadProgressionContext = {
  active_plan_load_check?: PlanLoadCheckContext;
  availability_cap_weekly_tss: number;
  availability_limited: boolean;
  available_hours: number;
  band_weekly_tss: { high: number; low: number };
  block_shape: string;
  current_ctl: number;
  maintenance_weekly_tss: number;
  ramp_band_ctl_per_week: { high: number; low: number; target: number };
  target_ctl: number | null;
  tss_per_hour: number;
  weeks: LoadProgressionWeekContext[];
};

export type AthleteContextBundle = {
  data_changes?: CoachDataChanges;
  active_plan: TrainingPlanContext | null;
  computed_age: number | null;
  ctl_ceiling_guidance: CTLCeilingGuidance;
  current_load: LoadSnapshotContext | null;
  goals: GoalContext[];
  hrv_history?: HrvHistoryEntry[];
  load_progression?: LoadProgressionContext | null;
  profile: AthleteProfileContext;
  recent_recovery: RecoveryLogContext[];
  schedule: ScheduleContext | null;
  thresholds: SportThresholdContext[];
};
