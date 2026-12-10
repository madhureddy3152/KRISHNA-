import React, { useState, useMemo } from "react";
import {
  X,
  Search,
  Link2,
  AlertCircle,
  Loader2,
  CheckCircle2,
  FileSearch,
  History,
  ShieldAlert,
  UserCheck,
  Layers,
} from "lucide-react";
import {
  useProblems,
  useBatchLinkIncidentsToProblem,
  useSearchExistingProblems,
  useAgentLinkIncidentToProblem,
  type ExistingProblemSearchItem,
} from "../../hooks/useProblems";

interface IncidentSummary {
  id: string;
  ticket_number: string;
  title: string;
  description?: string;
  category?: string;
  subcategory?: string;
  configuration_item?: string;
  customer_id?: string;
}

interface LinkToExistingProblemModalProps {
  isOpen: boolean;
  onClose: () => void;
  selectedIncidents?: IncidentSummary[];
  incidentIds?: string[];
  incidentNumbers?: string[];
  mode?: "check" | "link" | "bulk";
  onRequestRaisePIR?: (note?: string) => void;
  onSuccess?: (problemId: string) => void;
  onLinked?: () => void;
}

export function LinkToExistingProblemModal({
  isOpen,
  onClose,
  selectedIncidents = [],
  incidentIds: propIncidentIds,
  mode,
  onRequestRaisePIR,
  onSuccess,
  onLinked,
}: LinkToExistingProblemModalProps) {
  const [search, setSearch] = useState("");
  const [categoryFilter, setCategoryFilter] = useState("");
  const [subcategoryFilter, setSubcategoryFilter] = useState("");
  const [ciFilter, setCiFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState<"active" | "historical" | "all">("active");
  const [selectedForConfirm, setSelectedForConfirm] = useState<ExistingProblemSearchItem | null>(null);
  const [linkReason, setLinkReason] = useState("");
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const incidentsList = Array.isArray(selectedIncidents) ? selectedIncidents : [];
  const isSingleIncidentWorkflow =
    mode === "check" || mode === "link" || (incidentsList.length === 1 && mode !== "bulk");
  const singleIncident = isSingleIncidentWorkflow ? incidentsList[0] : undefined;

  // Derive customer ID if all selected incidents belong to the same customer
  const firstCustomer = incidentsList[0]?.customer_id;
  const isUniformCustomer =
    incidentsList.length > 0 && incidentsList.every((inc) => inc?.customer_id === firstCustomer);
  const effectiveCustomerId = isUniformCustomer ? firstCustomer : undefined;

  // Single-incident agent workflow uses tenant-scoped /problems/existing-search
  const { data: existingSearchData, isLoading: isSearchLoading } = useSearchExistingProblems(
    {
      incident_id: singleIncident?.id,
      customer_id: effectiveCustomerId,
      search: search.trim() || undefined,
      category: categoryFilter.trim() || undefined,
      subcategory: subcategoryFilter.trim() || undefined,
      configuration_item: ciFilter.trim() || undefined,
      status: statusFilter,
      include_historical: true,
      limit: 50,
    },
    { enabled: isOpen && isSingleIncidentWorkflow }
  );

  // Legacy bulk mode keeps useProblems for queue multi-select
  const { data: bulkProblemsData, isLoading: isBulkLoading } = useProblems(
    {
      search: search || undefined,
      status: statusFilter === "all" ? undefined : statusFilter === "historical" ? "Resolved" : "active",
      customer_id: effectiveCustomerId,
      size: 50,
    },
    { enabled: isOpen && !isSingleIncidentWorkflow }
  );

  const agentLinkMutation = useAgentLinkIncidentToProblem();
  const batchLinkMutation = useBatchLinkIncidentsToProblem();

  const displayedProblems = useMemo(() => {
    if (!isSingleIncidentWorkflow) {
      return (bulkProblemsData?.items || []).map((p) => ({
        id: p.id,
        problem_number: p.problem_number,
        title: p.title,
        description: p.description,
        category: p.category,
        subcategory: p.subcategory,
        configuration_item: p.configuration_item,
        affected_service: p.affected_service,
        status: p.status,
        priority: p.priority,
        problem_manager_id: p.problem_manager_id,
        problem_manager_name: p.problem_manager_name,
        assigned_group: p.assigned_group,
        customer_id: p.customer_id,
        customer_name: p.customer_name,
        linked_incidents_count: p.linked_incidents_count || 0,
        is_historical: ["resolved", "closed"].includes((p.status || "").toLowerCase()),
        is_linkable: !["resolved", "closed", "cancelled"].includes((p.status || "").toLowerCase()),
        created_at: p.created_at,
      })) as ExistingProblemSearchItem[];
    }
    if (statusFilter === "active") return existingSearchData?.active_items || [];
    if (statusFilter === "historical") return existingSearchData?.historical_items || [];
    return existingSearchData?.items || [];
  }, [isSingleIncidentWorkflow, existingSearchData, bulkProblemsData, statusFilter]);

  if (!isOpen) return null;

  const isLoading = isSingleIncidentWorkflow ? isSearchLoading : isBulkLoading;
  const incidentIds =
    incidentsList.length > 0 ? incidentsList.map((i) => i.id) : propIncidentIds || [];

  const handleConfirmSingleLink = async () => {
    if (!singleIncident || !selectedForConfirm) return;
    setErrorMsg(null);
    try {
      await agentLinkMutation.mutateAsync({
        problemId: selectedForConfirm.id,
        incidentId: singleIncident.id,
        confirmed: true,
        linkReason: linkReason.trim() || undefined,
      });
      if (onSuccess) onSuccess(selectedForConfirm.id);
      if (onLinked) onLinked();
      setSelectedForConfirm(null);
      setLinkReason("");
      onClose();
    } catch (err: any) {
      const msg =
        err.response?.data?.detail || err.message || "Failed to link incident to problem.";
      setErrorMsg(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
  };

  const handleBulkLink = async (problemId: string) => {
    setErrorMsg(null);
    try {
      await batchLinkMutation.mutateAsync({
        problemId,
        incidentIds,
        linkReason: `Linked from Incident Management multi-select (${incidentIds.length} incidents)`,
      });
      if (onSuccess) onSuccess(problemId);
      if (onLinked) onLinked();
      onClose();
    } catch (err: any) {
      const msg =
        err.response?.data?.detail || err.message || "Failed to link incidents to problem.";
      setErrorMsg(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
  };

  const applyIncidentHints = () => {
    if (!singleIncident) return;
    setSearch(singleIncident.title || "");
    if (singleIncident.category) setCategoryFilter(singleIncident.category);
    if (singleIncident.subcategory) setSubcategoryFilter(singleIncident.subcategory);
    if (singleIncident.configuration_item) setCiFilter(singleIncident.configuration_item);
  };

  const categoryMismatch =
    Boolean(selectedForConfirm && singleIncident?.category && selectedForConfirm.category) &&
    selectedForConfirm!.category!.trim().toLowerCase() !==
      singleIncident!.category!.trim().toLowerCase();

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-900/60 backdrop-blur-xs animate-in fade-in duration-150">
      <div className="bg-white rounded-xl shadow-2xl border border-slate-200 w-full max-w-4xl max-h-[88vh] flex flex-col overflow-hidden animate-in zoom-in-95 duration-150">
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b border-slate-200 bg-slate-50/80">
          <div>
            <h3 className="text-base font-extrabold text-slate-900 flex items-center gap-2">
              <Link2 className="h-4 w-4 text-[#1B45A8]" />
              {mode === "check"
                ? "Check Existing Problems"
                : isSingleIncidentWorkflow
                  ? "Link Incident to Existing Problem"
                  : "Link Incidents to Existing Problem"}
            </h3>
            <p className="text-xs text-slate-500 mt-0.5">
              {singleIncident ? (
                <>
                  Verify if <span className="font-mono font-bold text-slate-800">{singleIncident.ticket_number}</span>{" "}
                  matches an already validated Problem before raising a new PIR.
                </>
              ) : (
                <>
                  Correlate {incidentsList.length} selected incident{incidentsList.length > 1 ? "s" : ""} under an active Problem record.
                </>
              )}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="p-1 rounded-lg text-slate-400 hover:text-slate-700 hover:bg-slate-100 transition cursor-pointer"
          >
            <X className="h-5 w-5" />
          </button>
        </div>

        {/* Search & Filters */}
        <div className="p-4 border-b border-slate-100 bg-white space-y-2.5">
          <div className="flex flex-wrap items-center gap-2.5">
            <div className="relative flex-1 min-w-[240px]">
              <Search className="absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
              <input
                type="text"
                value={search}
                onChange={(e) => {
                  setSearch(e.target.value);
                  setSelectedForConfirm(null);
                }}
                placeholder="Search by PRB number, short description, category, CI, or symptoms..."
                className="w-full pl-9 pr-4 py-2 text-xs font-medium border border-slate-300 rounded-lg focus:outline-hidden focus:border-[#1B45A8] focus:ring-1 focus:ring-[#1B45A8]"
              />
            </div>

            <select
              value={statusFilter}
              onChange={(e) => {
                setStatusFilter(e.target.value as any);
                setSelectedForConfirm(null);
              }}
              className="text-xs font-bold border border-slate-300 rounded-lg px-3 py-2 bg-slate-50 text-slate-700 cursor-pointer focus:outline-hidden focus:border-[#1B45A8]"
              title="Filter by Problem status"
            >
              <option value="active">Active (New / Assess / RCA / Fix in Progress)</option>
              <option value="historical">Historical Reference (Resolved / Closed)</option>
              <option value="all">All Statuses</option>
            </select>

            {singleIncident && (
              <button
                type="button"
                onClick={applyIncidentHints}
                className="px-3 py-2 text-xs font-semibold text-[#1B45A8] bg-[#EEF6FD] hover:bg-blue-100 border border-[#CFE3F6] rounded-lg transition cursor-pointer"
                title="Populate filters from this incident's title, category, and CI"
              >
                Use Incident Details
              </button>
            )}
          </div>

          {isSingleIncidentWorkflow && (
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <input
                type="text"
                value={categoryFilter}
                onChange={(e) => setCategoryFilter(e.target.value)}
                placeholder="Filter Category..."
                className="px-3 py-1.5 text-xs border border-slate-200 rounded-lg bg-slate-50/60 focus:outline-hidden focus:border-[#1B45A8]"
              />
              <input
                type="text"
                value={subcategoryFilter}
                onChange={(e) => setSubcategoryFilter(e.target.value)}
                placeholder="Filter Subcategory..."
                className="px-3 py-1.5 text-xs border border-slate-200 rounded-lg bg-slate-50/60 focus:outline-hidden focus:border-[#1B45A8]"
              />
              <input
                type="text"
                value={ciFilter}
                onChange={(e) => setCiFilter(e.target.value)}
                placeholder="Filter Configuration Item (CI)..."
                className="px-3 py-1.5 text-xs border border-slate-200 rounded-lg bg-slate-50/60 focus:outline-hidden focus:border-[#1B45A8]"
              />
            </div>
          )}
        </div>

        {errorMsg && (
          <div className="mx-6 mt-3 p-3 rounded-lg bg-rose-50 border border-rose-200 text-rose-800 text-xs flex items-center gap-2">
            <AlertCircle className="h-4 w-4 shrink-0" />
            <span>{errorMsg}</span>
          </div>
        )}

        {/* Confirmation Banner before Linking */}
        {selectedForConfirm && singleIncident && (
          <div className="mx-6 mt-3 p-4 rounded-lg bg-[#EEF6FD] border border-[#CFE3F6] space-y-3 text-xs">
            <div className="flex items-start justify-between gap-3">
              <div className="flex items-start gap-2.5">
                <CheckCircle2 className="h-4 w-4 text-[#1B45A8] shrink-0 mt-0.5" />
                <div>
                  <p className="font-extrabold text-slate-900">
                    Confirm Link: {singleIncident.ticket_number} &rarr; {selectedForConfirm.problem_number}
                  </p>
                  <p className="text-slate-700 mt-0.5">
                    {selectedForConfirm.title} ({selectedForConfirm.status}) &bull; Manager:{" "}
                    {selectedForConfirm.problem_manager_name || "Unassigned"}
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setSelectedForConfirm(null)}
                className="text-slate-500 hover:text-slate-800 text-xs font-semibold cursor-pointer"
              >
                Change
              </button>
            </div>

            {categoryMismatch && (
              <div className="p-2.5 rounded-md bg-amber-50 border border-amber-200 text-amber-900 flex items-center gap-2">
                <ShieldAlert className="h-4 w-4 text-amber-600 shrink-0" />
                <span>
                  Category differs (Incident: <strong>{singleIncident.category}</strong> vs Problem:{" "}
                  <strong>{selectedForConfirm.category}</strong>). Confirm this match only if the underlying root cause is the same.
                </span>
              </div>
            )}

            <div>
              <label className="block font-semibold text-slate-700 mb-1">
                Linking Notes / Matching Symptoms (optional)
              </label>
              <input
                type="text"
                value={linkReason}
                onChange={(e) => setLinkReason(e.target.value)}
                placeholder="e.g. Same service outage / identical CI and error symptoms..."
                className="w-full px-3 py-1.5 text-xs bg-white border border-slate-300 rounded-lg focus:outline-hidden focus:border-[#1B45A8]"
              />
            </div>

            <div className="flex items-center justify-end gap-2">
              <button
                type="button"
                onClick={() => setSelectedForConfirm(null)}
                className="px-3 py-1.5 rounded-lg text-xs font-semibold text-slate-700 bg-white border border-slate-300 hover:bg-slate-50 cursor-pointer"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={agentLinkMutation.isPending}
                onClick={handleConfirmSingleLink}
                className="inline-flex items-center gap-1.5 px-4 py-1.5 rounded-lg text-xs font-bold text-white bg-[#1B45A8] hover:bg-[#153784] shadow-2xs transition cursor-pointer disabled:opacity-50"
              >
                {agentLinkMutation.isPending ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <Link2 className="h-3.5 w-3.5" />
                )}
                <span>Confirm &amp; Link Problem (No PIR Created)</span>
              </button>
            </div>
          </div>
        )}

        {/* Problems List */}
        <div className="flex-1 overflow-y-auto min-h-0 p-4 space-y-2.5">
          {statusFilter === "historical" && (
            <div className="p-3 rounded-lg bg-amber-50 border border-amber-200 text-amber-900 text-xs flex items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <History className="h-4 w-4 text-amber-700 shrink-0" />
                <span>
                  Resolved and Closed Problems are shown for <strong>historical reference only</strong> and cannot be linked directly. Raise a new PIR if the issue has recurred.
                </span>
              </div>
              {onRequestRaisePIR && (
                <button
                  type="button"
                  onClick={() => {
                    onClose();
                    onRequestRaisePIR();
                  }}
                  className="shrink-0 px-3 py-1 rounded-md text-xs font-bold text-amber-900 bg-white border border-amber-300 hover:bg-amber-100 cursor-pointer"
                >
                  Raise New PIR
                </button>
              )}
            </div>
          )}

          {isLoading ? (
            <div className="p-12 text-center text-slate-500">
              <Loader2 className="h-6 w-6 animate-spin mx-auto text-[#1B45A8] mb-2" />
              <p className="text-xs font-bold">Searching authorized Problems...</p>
            </div>
          ) : displayedProblems.length === 0 ? (
            <div className="p-10 text-center text-slate-500 space-y-2">
              <p className="text-xs font-bold text-slate-700">
                No matching {statusFilter === "historical" ? "historical" : "active"} Problem records found.
              </p>
              <p className="text-[11px] text-slate-400">
                Adjust your search keywords or raise a new Problem Investigation Request (PIR) for Problem Manager validation.
              </p>
              {onRequestRaisePIR && (
                <div className="pt-2">
                  <button
                    type="button"
                    onClick={() => {
                      onClose();
                      onRequestRaisePIR();
                    }}
                    className="inline-flex items-center gap-1.5 px-4 py-2 rounded-lg text-xs font-bold text-amber-900 bg-amber-50 hover:bg-amber-100 border border-amber-300 transition cursor-pointer"
                  >
                    <FileSearch className="h-3.5 w-3.5" />
                    <span>No Match Found — Raise New PIR</span>
                  </button>
                </div>
              )}
            </div>
          ) : (
            displayedProblems.map((prob) => {
              const isSelected = selectedForConfirm?.id === prob.id;
              return (
                <div
                  key={prob.id}
                  className={`rounded-lg border p-3.5 transition ${
                    isSelected
                      ? "border-[#1B45A8] bg-[#EEF6FD]/50"
                      : prob.is_historical
                        ? "border-slate-200 bg-slate-50/70"
                        : "border-slate-200 bg-white hover:border-slate-300"
                  }`}
                >
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="space-y-1 flex-1 min-w-[260px]">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono font-extrabold text-xs text-[#1B45A8]">
                          {prob.problem_number}
                        </span>
                        <span
                          className={`px-2 py-0.5 rounded-md text-[10px] font-bold border ${
                            prob.is_historical
                              ? "bg-slate-100 text-slate-700 border-slate-300"
                              : "bg-blue-50 text-blue-700 border-blue-200"
                          }`}
                        >
                          {prob.status}
                        </span>
                        <span className="px-2 py-0.5 rounded-md text-[10px] font-semibold bg-slate-100 text-slate-700">
                          {prob.priority}
                        </span>
                        {prob.is_historical && (
                          <span className="px-2 py-0.5 rounded-md text-[10px] font-semibold bg-amber-50 text-amber-800 border border-amber-200">
                            Historical Reference
                          </span>
                        )}
                      </div>

                      <p className="text-xs font-bold text-slate-900">{prob.title}</p>

                      {prob.description && (
                        <p className="text-[11px] text-slate-600 line-clamp-2">{prob.description}</p>
                      )}

                      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 pt-1 text-[11px] text-slate-600">
                        <span className="inline-flex items-center gap-1">
                          <Layers className="h-3 w-3 text-slate-400" />
                          <span>
                            {prob.category || "General"}
                            {prob.subcategory ? ` / ${prob.subcategory}` : ""}
                          </span>
                        </span>
                        {prob.configuration_item && (
                          <span>
                            CI: <strong className="text-slate-800">{prob.configuration_item}</strong>
                          </span>
                        )}
                        <span className="inline-flex items-center gap-1">
                          <UserCheck className="h-3 w-3 text-slate-400" />
                          <span>
                            PM: <strong className="text-slate-800">{prob.problem_manager_name || "Unassigned"}</strong>
                          </span>
                        </span>
                        <span className="inline-flex items-center px-1.5 py-0.5 rounded bg-slate-100 text-slate-700 font-semibold">
                          {prob.linked_incidents_count || 0} related incident{(prob.linked_incidents_count || 0) === 1 ? "" : "s"}
                        </span>
                      </div>
                    </div>

                    <div className="flex items-center gap-2 shrink-0">
                      {prob.is_linkable ? (
                        isSingleIncidentWorkflow ? (
                          <button
                            type="button"
                            onClick={() => {
                              setErrorMsg(null);
                              setSelectedForConfirm(prob);
                            }}
                            disabled={agentLinkMutation.isPending}
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-bold bg-[#1B45A8] text-white hover:bg-[#153784] transition shadow-2xs cursor-pointer disabled:opacity-50"
                          >
                            <Link2 className="h-3.5 w-3.5" />
                            <span>{isSelected ? "Selected" : "Link Existing Problem"}</span>
                          </button>
                        ) : (
                          <button
                            type="button"
                            onClick={() => handleBulkLink(prob.id)}
                            disabled={batchLinkMutation.isPending}
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-bold bg-[#1B45A8] text-white hover:bg-[#153784] transition shadow-2xs cursor-pointer disabled:opacity-50"
                          >
                            <Link2 className="h-3.5 w-3.5" />
                            <span>Link Incidents</span>
                          </button>
                        )
                      ) : (
                        onRequestRaisePIR && (
                          <button
                            type="button"
                            onClick={() => {
                              onClose();
                              onRequestRaisePIR(
                                `Recurrence potentially related to ${prob.status.toLowerCase()} Problem ${prob.problem_number} (${prob.title}).`
                              );
                            }}
                            className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg text-xs font-bold text-amber-800 bg-amber-50 hover:bg-amber-100 border border-amber-300 transition cursor-pointer"
                            title="Resolved/Closed Problems cannot be linked automatically — raise a PIR for Problem Manager review"
                          >
                            <FileSearch className="h-3.5 w-3.5" />
                            <span>Raise New PIR</span>
                          </button>
                        )
                      )}
                    </div>
                  </div>
                </div>
              );
            })
          )}
        </div>

        {/* Footer */}
        <div className="px-6 py-3 border-t border-slate-200 bg-slate-50/80 flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs text-slate-500 font-semibold">
            {displayedProblems.length} Problem{displayedProblems.length === 1 ? "" : "s"} shown in authorized scope
          </span>
          <div className="flex items-center gap-2">
            {onRequestRaisePIR && (
              <button
                type="button"
                onClick={() => {
                  onClose();
                  onRequestRaisePIR();
                }}
                className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-xs font-bold text-amber-900 bg-amber-50 hover:bg-amber-100 border border-amber-300 transition cursor-pointer"
              >
                <FileSearch className="h-3.5 w-3.5" />
                <span>Raise New PIR Instead</span>
              </button>
            )}
            <button
              type="button"
              onClick={onClose}
              className="px-4 py-1.5 rounded-lg text-xs font-bold text-slate-700 bg-white border border-slate-300 hover:bg-slate-50 transition cursor-pointer"
            >
              Close
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
