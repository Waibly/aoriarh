"use client";

import { useEffect, useState } from "react";
import { useSession } from "next-auth/react";
import { apiFetch } from "@/lib/api";
import { INCIDENT_LEVELS, type IncidentAlert } from "@/lib/incident-levels";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";

type Item = {
  id: string;
  created: number;
  alert?: IncidentAlert;
  user?: { name: string; email: string } | null;
};

const when = (seconds: number) =>
  new Date(seconds * 1000).toLocaleString("fr-FR", {
    timeZone: "Europe/Paris",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });

/** What went wrong for this client over 30 days, in plain words. */
export function ClientIncidentsCard({ accountId }: { accountId: string }) {
  const { data: session } = useSession();
  const token = session?.access_token;
  const [items, setItems] = useState<Item[] | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!token) return;
    let active = true;
    apiFetch<{ items: Item[] }>(
      `/telemetry/admin/incidents?account_id=${encodeURIComponent(accountId)}`,
      { token }
    )
      .then((data) => {
        if (active)
          setItems(
            data.items.filter((i) => i.alert && i.alert.level !== "normal")
          );
      })
      .catch(() => active && setFailed(true));
    return () => {
      active = false;
    };
  }, [token, accountId]);

  return (
    <Card className="border shadow-none">
      <CardHeader>
        <CardTitle className="text-base">Problèmes rencontrés</CardTitle>
        <p className="text-muted-foreground text-xs">
          30 derniers jours · les alertes normales (session expirée, saisie
          refusée…) ne sont pas listées
        </p>
      </CardHeader>
      <CardContent>
        {failed ? (
          <p className="text-muted-foreground text-sm">
            Impossible de charger les problèmes de ce client.
          </p>
        ) : items === null ? (
          <Skeleton className="h-16 w-full" />
        ) : items.length === 0 ? (
          <p className="text-muted-foreground text-sm">
            Aucun problème rencontré ces 30 derniers jours.
          </p>
        ) : (
          <ul className="divide-y">
            {items.map((item) => {
              const level = INCIDENT_LEVELS[item.alert!.level];
              return (
                <li key={item.id} className="flex flex-wrap gap-3 py-3">
                  <Badge variant="outline" className={level.className}>
                    {level.label}
                  </Badge>
                  <div className="min-w-0 flex-1">
                    <p className="text-sm font-medium">{item.alert!.title}</p>
                    {item.alert!.what && (
                      <p className="text-muted-foreground mt-0.5 text-xs">
                        {item.alert!.what}
                      </p>
                    )}
                    <p className="text-muted-foreground mt-1 text-xs">
                      {when(item.created)}
                      {item.user ? ` · ${item.user.name}` : ""}
                    </p>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
