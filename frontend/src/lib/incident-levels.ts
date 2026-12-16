/** Mirrors backend/app/observability/alerts.py levels. */
export type IncidentLevel = "urgent" | "client" | "tech" | "normal";

export type IncidentAlert = {
  level: IncidentLevel;
  title: string;
  what: string;
};

export const INCIDENT_LEVELS: Record<
  IncidentLevel,
  { label: string; className: string }
> = {
  urgent: {
    label: "Urgent",
    className:
      "border-red-300 bg-red-50 text-red-800 dark:border-red-800 dark:bg-red-950 dark:text-red-200",
  },
  client: {
    label: "Client gêné",
    className:
      "border-orange-300 bg-orange-50 text-orange-800 dark:border-orange-800 dark:bg-orange-950 dark:text-orange-200",
  },
  tech: {
    label: "Technique",
    className:
      "border-sky-300 bg-sky-50 text-sky-800 dark:border-sky-800 dark:bg-sky-950 dark:text-sky-200",
  },
  normal: {
    label: "Normal",
    className: "text-muted-foreground",
  },
};
