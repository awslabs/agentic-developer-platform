import { useId, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/Button";
import { ProviderIcon } from "@/components/ui/ProviderIcon";
import type { AtlassianConnectionStatus } from "@/services/oauthConnections";

type Props = {
  status: AtlassianConnectionStatus | null;
  loading: boolean;
  busy: boolean;
  isPlatformAdmin: boolean;
  onRefresh: () => void;
  onConnect: (capability?: "reads" | "jira-writes") => void;
  onSelectSite: (site: string) => void;
  onDisconnect: () => void;
  onPrepare: () => void;
  sharedAccess?: ReactNode;
  legacyConnection?: ReactNode;
};

function siteDisplay(
  site: { name?: string | null; url?: string | null } | undefined,
) {
  let address = "";
  try {
    const parsed = new URL(site?.url ?? "");
    if (parsed.protocol === "https:" && !parsed.username && !parsed.password)
      address = parsed.hostname;
  } catch {
    /* Older connections may have no display metadata. Do not expose their IDs as names. */
  }
  return { name: site?.name?.trim() || address, address };
}

export function AtlassianCard({
  status,
  loading,
  busy,
  isPlatformAdmin,
  onRefresh,
  onConnect,
  onSelectSite,
  onDisconnect,
  onPrepare,
  sharedAccess,
  legacyConnection,
}: Props) {
  const id = useId();
  const [tab, setTab] = useState<"personal" | "shared">("personal");
  const [sharedOpened, setSharedOpened] = useState(false);
  const connection = status?.connection;
  const selected = connection?.site_details?.find(
    (site) => site.id === connection.selected_site_id,
  );
  const display = siteDisplay(selected);
  const canConnect =
    status?.status === "ready" || status?.status === "consent_required";
  const linked = status?.status === "ready" && !!connection?.selected_site_id;
  const pending = !!status?.pending_observation;
  const writeConsent = connection?.jira_write_consent;
  const requestWrites =
    linked &&
    !pending &&
    status?.capabilities?.jira_writes === true &&
    writeConsent !== true;
  const label = loading
    ? "Checking connection"
    : status?.status === "policy_blocked"
      ? "Approval needed"
      : status?.status === "setup_required"
        ? "Setup needed"
        : !canConnect
          ? "Status unavailable"
          : pending
            ? "Finish connecting"
            : status?.status === "consent_required"
              ? "Verify account"
              : !connection
                ? "Not connected"
                : !connection.selected_site_id
                  ? "Choose a site"
                  : "Account connected";
  const primary = pending
    ? "Finish connecting Atlassian"
    : connection
      ? "Reconnect Atlassian"
      : "Connect Atlassian";
  const changeTab = (next: "personal" | "shared") => {
    setTab(next);
    if (next === "shared") setSharedOpened(true);
  };

  return (
    <section
      id="atlassian"
      aria-label="Atlassian — Jira & Confluence"
      className="scroll-mt-32 overflow-hidden rounded-xl border border-gray-200 bg-white shadow-sm dark:border-gray-700 dark:bg-gray-900"
    >
      <div className="flex flex-wrap items-center justify-between gap-3 px-6 py-5">
        <div className="flex items-center gap-3">
          <div className="rounded-xl bg-blue-50 p-3 dark:bg-blue-950">
            <ProviderIcon provider="jira" className="h-6 w-6" />
          </div>
          <div>
            <h3 className="text-base font-semibold text-gray-900 dark:text-white">
              Atlassian — Jira &amp; Confluence
            </h3>
            <p className="mt-1 text-sm text-gray-500 dark:text-gray-400">
              Connect the work your agents need.
            </p>
          </div>
        </div>
      </div>
      {isPlatformAdmin && (
        <div
          role="tablist"
          aria-label="Atlassian connection type"
          className="flex gap-5 border-b border-gray-200 px-6 dark:border-gray-700"
          onKeyDown={(event) => {
            if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key))
              return;
            event.preventDefault();
            const next =
              event.key === "Home"
                ? "personal"
                : event.key === "End"
                  ? "shared"
                  : tab === "personal"
                    ? "shared"
                    : "personal";
            changeTab(next);
            document.getElementById(`${id}-${next}-tab`)?.focus();
          }}
        >
          {(["personal", "shared"] as const).map((value) => (
            <button
              key={value}
              id={`${id}-${value}-tab`}
              role="tab"
              type="button"
              aria-selected={tab === value}
              aria-controls={`${id}-${value}-panel`}
              tabIndex={tab === value ? 0 : -1}
              onClick={() => changeTab(value)}
              className={`border-b-2 py-3 text-sm font-medium focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-600 ${tab === value ? "border-primary-600 text-primary-700 dark:text-primary-400" : "border-transparent text-gray-500 hover:text-gray-800 dark:text-gray-400 dark:hover:text-gray-200"}`}
            >
              {value === "personal" ? "My account" : "Shared product access"}
            </button>
          ))}
        </div>
      )}
      <div
        id={`${id}-personal-panel`}
        role={isPlatformAdmin ? "tabpanel" : undefined}
        aria-labelledby={isPlatformAdmin ? `${id}-personal-tab` : undefined}
        hidden={tab !== "personal"}
        className="space-y-5 p-6"
      >
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h4 className="font-medium text-gray-900 dark:text-white">
              Your Atlassian account
            </h4>
            <p className="mt-1 max-w-xl text-sm text-gray-600 dark:text-gray-400">
              For agents working on your behalf. Your Atlassian permissions
              apply.
            </p>
          </div>
          <span
            role="status"
            className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium ${linked && !loading ? "bg-green-50 text-green-800 dark:bg-green-950 dark:text-green-300" : "bg-gray-100 text-gray-700 dark:bg-gray-800 dark:text-gray-300"}`}
          >
            <span
              className={`h-1.5 w-1.5 rounded-full ${linked && !loading ? "bg-green-500" : "bg-gray-400"}`}
              aria-hidden="true"
            />
            {label}
          </span>
        </div>
        {!loading && !canConnect && (
          <div
            role="alert"
            className="rounded-lg bg-amber-50 p-4 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-200"
          >
            <p>
              {isPlatformAdmin &&
              status?.status === "setup_required" &&
              status.owner === "platform_admin"
                ? "Complete and verify the deployment setup before users connect."
                : isPlatformAdmin &&
                    status?.status === "unavailable" &&
                    status.owner === "platform_admin"
                  ? "Reconcile the deployment configuration before trying setup again."
                  : status?.action ||
                    "We could not check your connection. Refresh the status to try again."}
            </p>
            {isPlatformAdmin &&
              status?.status === "setup_required" &&
              status.owner === "platform_admin" && (
                <Button
                  className="mt-3"
                  size="sm"
                  disabled={busy}
                  onClick={onPrepare}
                >
                  Prepare Atlassian connection
                </Button>
              )}
          </div>
        )}
        {!loading && canConnect && (
          <>
            {connection && (
              <div className="rounded-lg border border-gray-200 p-4 dark:border-gray-700">
                <div className="text-xs font-medium uppercase tracking-wide text-gray-500 dark:text-gray-400">
                  Atlassian site
                </div>
                {connection.sites.length > 1 ? (
                  <label className="mt-2 block">
                    <span className="sr-only">Atlassian site</span>
                    <select
                      value={connection.selected_site_id ?? ""}
                      disabled={busy}
                      onChange={(event) => onSelectSite(event.target.value)}
                      className="w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm text-gray-900 focus:border-primary-500 focus:outline-none focus:ring-2 focus:ring-primary-500 dark:border-gray-600 dark:bg-gray-800 dark:text-white"
                    >
                      <option value="" disabled>
                        Choose a site
                      </option>
                      {connection.sites.map((site, index) => {
                        const details = siteDisplay(
                          connection.site_details?.find(
                            (item) => item.id === site,
                          ),
                        );
                        return (
                          <option
                            key={site}
                            value={site}
                            disabled={!details.name}
                          >
                            {details.name
                              ? `${details.name}${details.address && details.address !== details.name ? ` — ${details.address}` : ""}`
                              : `Site ${index + 1} — name unavailable`}
                          </option>
                        );
                      })}
                    </select>
                  </label>
                ) : connection.sites.length === 1 ? (
                  <>
                    <p className="mt-2 break-words font-medium text-gray-900 dark:text-white">
                      {display.name || "Your connected Atlassian site"}
                    </p>
                    {display.address && display.address !== display.name && (
                      <p className="mt-1 break-all text-sm text-gray-500 dark:text-gray-400">
                        {display.address}
                      </p>
                    )}
                  </>
                ) : (
                  <p className="mt-2 text-sm text-gray-600 dark:text-gray-400">
                    No sites are available to this account. Reconnect to check
                    your Atlassian access.
                  </p>
                )}
                {connection.selected_site_id && !display.name && (
                  <p className="mt-2 text-sm text-gray-500 dark:text-gray-400">
                    The site name is unavailable for this saved connection.
                  </p>
                )}
              </div>
            )}
            {connection?.sites.length === 1 && !connection.selected_site_id && (
              <Button
                disabled={busy}
                onClick={() => onSelectSite(connection.sites[0])}
              >
                Use this site
              </Button>
            )}
            {pending && (
              <p className="text-sm text-gray-600 dark:text-gray-400">
                Your Atlassian approval is saved. Finish connecting to verify
                your access.
              </p>
            )}
            {!connection && !pending && (
              <p className="text-sm text-gray-600 dark:text-gray-400">
                Sign in to Atlassian, approve access, then return here to
                finish. ADP will discover your sites.
              </p>
            )}
            {linked && !pending && (
              <div className="flex flex-col items-start justify-between gap-4 rounded-lg sm:flex-row sm:items-center bg-gray-50 p-4 dark:bg-gray-800/60">
                <div className="min-w-0 flex-1">
                  <h5 className="text-sm font-medium text-gray-900 dark:text-white">
                    Create and update Jira issues
                  </h5>
                  <p className="mt-1 text-sm text-gray-600 dark:text-gray-400">
                    {writeConsent === true
                      ? "Atlassian approval is saved. Available actions also depend on workspace tool permissions and service availability."
                      : requestWrites
                        ? "Approve this if you want your agents to create backlog items or make changes in Jira."
                        : "Your connection is saved. Available actions depend on workspace tool permissions and service availability."}
                  </p>
                </div>
                {requestWrites ? (
                  <Button
                    size="sm"
                    disabled={busy}
                    onClick={() => onConnect("jira-writes")}
                  >
                    Allow Jira changes
                  </Button>
                ) : writeConsent === true ? (
                  <span className="text-sm font-medium text-green-700 dark:text-green-400">
                    Consent approved
                  </span>
                ) : null}
              </div>
            )}
            {(!linked || pending) && (
              <Button disabled={busy} onClick={() => onConnect()}>
                {primary}
              </Button>
            )}
          </>
        )}
        {!loading && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-gray-100 pt-4 dark:border-gray-800">
            <Button
              variant="ghost"
              size="sm"
              disabled={busy}
              onClick={onRefresh}
            aria-label="Refresh status for Atlassian"
            >
              Refresh status<span className="sr-only"> for Atlassian</span>
            </Button>
            {connection && canConnect && (
              <details className="relative text-sm">
                <summary className="cursor-pointer rounded-lg px-3 py-1.5 font-medium text-gray-600 hover:bg-gray-50 dark:text-gray-300 dark:hover:bg-gray-800">
                  Manage connection
                </summary>
                <div className="mt-2 flex flex-wrap gap-2">
                  {linked && !pending && (
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={busy}
                      onClick={() => onConnect()}
                    >
                      Reconnect Atlassian
                    </Button>
                  )}
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={busy}
                    className="text-red-700 dark:text-red-400"
                    onClick={onDisconnect}
                  >
                    Disconnect Atlassian
                  </Button>
                </div>
              </details>
            )}
          </div>
        )}
        {legacyConnection}
      </div>
      {isPlatformAdmin && (
        <div
          id={`${id}-shared-panel`}
          role="tabpanel"
          aria-labelledby={`${id}-shared-tab`}
          hidden={tab !== "shared"}
          className="p-6"
        >
          <div className="mb-5">
            <span className="text-xs font-medium uppercase tracking-wide text-gray-500 dark:text-gray-400">
              Administrator setup
            </span>
            <h4 className="mt-1 font-medium text-gray-900 dark:text-white">
              Jira access shared with products
            </h4>
            <p className="mt-2 max-w-xl text-sm text-gray-600 dark:text-gray-400">
              Connect an organization-managed identity, then choose which
              products can use it. Product members and their agents use this
              shared access.
            </p>
          </div>
          {sharedOpened && sharedAccess}
        </div>
      )}
    </section>
  );
}
