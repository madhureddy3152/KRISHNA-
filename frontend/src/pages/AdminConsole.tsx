import { useState, useEffect, useMemo } from "react";
import { 
  FolderTree, Sliders, Clock, RefreshCw, ShieldAlert, Plus, Trash2, Edit2, Check, X, Settings2, Save, Layers, Calendar, Globe, GitFork, Activity, AlertCircle
} from "lucide-react";
import { 
  useCategories, usePaginatedCategories, useCreateCategory, useUpdateCategory, useToggleCategoryStatus, useDeleteCategory,
  useCreateSubCategory, useUpdateSubCategory, useToggleSubCategoryStatus, useDeleteSubCategory,
  type Category, type SubCategory
} from "../hooks/useCategories";
import { useAdminConfig, useUpdateAdminConfig } from "../hooks/useAdminConfig";
import { RoutingRulesTab } from "../components/RoutingRulesTab";
import { IncidentFormConfigTab } from "../components/IncidentFormConfigTab";
import { PaginationControl } from "../components/PaginationControl";

export function AdminConsole() {
  const [activeTab, setActiveTab] = useState<"categories" | "incident_form">("categories");

  // Category Pagination State
  const [catPage, setCatPage] = useState(1);
  const [catPageSize, setCatPageSize] = useState(10);

  const { data: categories = [] } = useCategories(true);
  const { data: paginatedData, isLoading: isCatLoading } = usePaginatedCategories({
    page: catPage,
    pageSize: catPageSize,
    includeInactive: true,
  });
  const createCategory = useCreateCategory();
  const updateCategory = useUpdateCategory();
  const toggleCategoryStatus = useToggleCategoryStatus();
  const deleteCategory = useDeleteCategory();
  const createSubCategory = useCreateSubCategory();
  const updateSubCategory = useUpdateSubCategory();
  const toggleSubCategoryStatus = useToggleSubCategoryStatus();
  const deleteSubCategory = useDeleteSubCategory();

  const { data: adminConfig } = useAdminConfig();
  const updateAdminConfig = useUpdateAdminConfig();

  // Category Modal Form State
  const [newCatName, setNewCatName] = useState("");
  const [initialSubcatName, setInitialSubcatName] = useState("");
  const [catError, setCatError] = useState("");
  const [isAddCatOpen, setIsAddCatOpen] = useState(false);
  const [editingCat, setEditingCat] = useState<Category | null>(null);
  const [catActionNotice, setCatActionNotice] = useState<{ message: string; blockedCategory?: Category } | null>(null);

  // Subcategory Modal Form State
  const [subParentCat, setSubParentCat] = useState<Category | null>(null);
  const [editingSub, setEditingSub] = useState<SubCategory | null>(null);
  const [subNameInput, setSubNameInput] = useState("");
  const [subError, setSubError] = useState("");
  const [isSubModalOpen, setIsSubModalOpen] = useState(false);

  const totalCategories = paginatedData?.total || 0;
  const totalCatPages = paginatedData?.total_pages || 1;

  useEffect(() => {
    if (catPage > totalCatPages && totalCatPages > 0) {
      setCatPage(totalCatPages);
    }
  }, [totalCatPages, catPage]);

  const paginatedCategories = paginatedData?.items || [];

  // Admin Config Local State
  const [reopenSlaPolicy, setReopenSlaPolicy] = useState("continue");
  const [reopenAssignmentPolicy, setReopenAssignmentPolicy] = useState("previous_engineer");
  const [autoCloseEnabled, setAutoCloseEnabled] = useState(true);
  const [autoCloseDays, setAutoCloseDays] = useState(5);
  const [ackSlaEnabled, setAckSlaEnabled] = useState(true);
  const [ackTargetMins, setAckTargetMins] = useState(15);

  // Business Hours State
  const [businessHoursMode, setBusinessHoursMode] = useState("24x7");
  const [bhStart, setBhStart] = useState("09:00");
  const [bhEnd, setBhEnd] = useState("18:00");
  const [bhDays, setBhDays] = useState<string[]>(["Mon", "Tue", "Wed", "Thu", "Fri"]);
  const [bhTimezone, setBhTimezone] = useState("Asia/Kolkata (IST +5:30)");

  useEffect(() => {
    if (adminConfig) {
      setReopenSlaPolicy(adminConfig.reopen_sla_policy || "continue");
      setReopenAssignmentPolicy(adminConfig.reopen_assignment_policy || "previous_engineer");
      setAutoCloseEnabled(adminConfig.auto_close_enabled ?? true);
      setAutoCloseDays(adminConfig.auto_close_days || 5);
      setAckSlaEnabled(adminConfig.acknowledgement_sla_enabled ?? true);
      setAckTargetMins(adminConfig.acknowledgement_target_minutes || 15);
      setBusinessHoursMode(adminConfig.default_business_hours_mode || "24x7");
      setBhStart(adminConfig.business_hours_start || "09:00");
      setBhEnd(adminConfig.business_hours_end || "18:00");
      if (adminConfig.business_days) {
        setBhDays(adminConfig.business_days.split(","));
      }
      if (adminConfig.timezone) {
        setBhTimezone(adminConfig.timezone);
      }
    }
  }, [adminConfig]);

  const toggleDay = (day: string) => {
    setBhDays(prev => 
      prev.includes(day) ? prev.filter(d => d !== day) : [...prev, day]
    );
  };


  const handleSaveConfig = () => {
    updateAdminConfig.mutate({
      reopen_sla_policy: reopenSlaPolicy,
      reopen_assignment_policy: reopenAssignmentPolicy,
      auto_close_enabled: autoCloseEnabled,
      auto_close_days: Number(autoCloseDays),
      acknowledgement_sla_enabled: ackSlaEnabled,
      acknowledgement_target_minutes: Number(ackTargetMins),
      default_business_hours_mode: businessHoursMode,
      business_hours_start: bhStart,
      business_hours_end: bhEnd,
      business_days: bhDays.join(","),
      timezone: bhTimezone,
    });
  };

  const handleSaveCategory = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = newCatName.trim();
    if (!trimmed) {
      setCatError("Category name cannot be empty.");
      return;
    }
    if (trimmed.length < 2) {
      setCatError("Category name must be at least 2 characters.");
      return;
    }
    if (trimmed.length > 100) {
      setCatError("Category name cannot exceed 100 characters.");
      return;
    }

    // Client-side quick check against existing categories loaded in this organization
    const isDuplicate = categories?.some(
      (c) =>
        (!editingCat || c.id !== editingCat.id) &&
        c.name.trim().toLowerCase() === trimmed.toLowerCase()
    );
    if (isDuplicate) {
      setCatError("A category with this name already exists.");
      return;
    }

    setCatError("");
    if (editingCat) {
      updateCategory.mutate(
        { id: editingCat.id, updates: { name: trimmed } },
        {
          onSuccess: () => {
            setNewCatName("");
            setCatError("");
            setEditingCat(null);
            setIsAddCatOpen(false);
          },
          onError: (err: any) => {
            const msg =
              err?.response?.data?.message ||
              err?.response?.data?.detail ||
              "Failed to update category. Please ensure the name is unique and try again.";
            setCatError(msg);
          },
        }
      );
    } else {
      const trimmedSub = initialSubcatName.trim();
      if (!trimmedSub) {
        setCatError("At least one active subcategory is required for a new category.");
        return;
      }
      if (trimmedSub.length < 2) {
        setCatError("Initial subcategory name must be at least 2 characters.");
        return;
      }
      if (trimmedSub.length > 100) {
        setCatError("Initial subcategory name cannot exceed 100 characters.");
        return;
      }

      createCategory.mutate(
        {
          name: trimmed,
          is_active: true,
          subcategories: [{ name: trimmedSub, is_active: true }],
        },
        {
          onSuccess: () => {
            setNewCatName("");
            setInitialSubcatName("");
            setCatError("");
            setIsAddCatOpen(false);
          },
          onError: (err: any) => {
            const msg =
              err?.response?.data?.message ||
              err?.response?.data?.detail ||
              "Failed to create category. Please ensure the name is unique and try again.";
            setCatError(msg);
          },
        }
      );
    }
  };

  const handleSaveSubcategory = (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = subNameInput.trim();
    if (!trimmed) {
      setSubError("Subcategory name cannot be empty.");
      return;
    }
    if (trimmed.length < 2) {
      setSubError("Subcategory name must be at least 2 characters.");
      return;
    }
    if (trimmed.length > 100) {
      setSubError("Subcategory name cannot exceed 100 characters.");
      return;
    }
    setSubError("");
    if (editingSub) {
      updateSubCategory.mutate(
        { subcategoryId: editingSub.id, updates: { name: trimmed } },
        {
          onSuccess: () => {
            setSubNameInput("");
            setEditingSub(null);
            setSubParentCat(null);
            setIsSubModalOpen(false);
          },
          onError: (err: any) => {
            setSubError(err?.response?.data?.message || err?.response?.data?.detail || "Failed to update subcategory.");
          },
        }
      );
    } else if (subParentCat) {
      createSubCategory.mutate(
        { categoryId: subParentCat.id, data: { name: trimmed } },
        {
          onSuccess: () => {
            setSubNameInput("");
            setSubParentCat(null);
            setIsSubModalOpen(false);
          },
          onError: (err: any) => {
            setSubError(err?.response?.data?.message || err?.response?.data?.detail || "Failed to create subcategory.");
          },
        }
      );
    }
  };

  return (
    <div className="space-y-8 w-full pb-16">
      {/* Console Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4 border-b border-slate-200 pb-5">
        <div>
          <h1 className="text-[24px] font-semibold text-[#2A262C] tracking-[-0.4px]">
            Admin System Configuration Console
          </h1>
          <p className="mt-1 text-[14px] text-[#69666D]">
            Manage database-driven incident workflows, dynamic categories, SLA policies, and auto-routing rules in real time.
          </p>
        </div>
      </div>

      {/* Navigation Tabs */}
      <div className="flex space-x-2 border-b border-slate-200 overflow-x-auto pb-1">
        <button
          onClick={() => setActiveTab("categories")}
          className={`flex items-center gap-2 px-4 py-2.5 rounded-lg font-extrabold text-[13px] transition ${
            activeTab === "categories"
              ? "bg-brand-600 text-white shadow-xs"
              : "bg-white text-slate-600 hover:bg-slate-100 border border-slate-200"
          }`}
        >
          <FolderTree className="h-4 w-4" /> Categories
        </button>

        <button
          onClick={() => setActiveTab("incident_form")}
          className={`flex items-center gap-2 px-4 py-2.5 rounded-lg font-extrabold text-[13px] transition ${
            activeTab === "incident_form"
              ? "bg-brand-600 text-white shadow-xs"
              : "bg-white text-slate-600 hover:bg-slate-100 border border-slate-200"
          }`}
        >
          <Sliders className="h-4 w-4" /> Incident Form Configuration
        </button>
      </div>

      {/* TAB: INCIDENT FORM CONFIGURATION */}
      {activeTab === "incident_form" && <IncidentFormConfigTab />}

      {/* TAB 1: CATEGORIES */}
      {activeTab === "categories" && (
        <div className="space-y-6">
          <div className="flex items-center justify-between">
            <div>
              <h3 className="text-[15px] font-extrabold text-slate-900">Category Taxonomy</h3>
              <p className="text-[13px] text-slate-500 font-medium">Categories dynamically populate incident creation forms and routing rules.</p>
            </div>
            <button
              onClick={() => {
                setCatError("");
                setNewCatName("");
                setInitialSubcatName("");
                setEditingCat(null);
                setIsAddCatOpen(true);
              }}
              className="inline-flex items-center gap-2 bg-brand-600 text-white px-4 py-2 rounded-lg text-[13px] font-bold shadow-sm hover:bg-brand-500 transition cursor-pointer"
            >
              <Plus className="h-4 w-4" /> Add Category
            </button>
          </div>

          {catActionNotice && (
            <div className="rounded-lg bg-amber-50 border border-amber-300 px-4 py-3 text-xs text-amber-950 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
              <div className="flex items-start gap-2">
                <AlertCircle className="h-4 w-4 text-amber-600 shrink-0 mt-0.5" />
                <span>{catActionNotice.message}</span>
              </div>
              <div className="flex items-center gap-2 shrink-0">
                {catActionNotice.blockedCategory &&
                  catActionNotice.blockedCategory.is_active !== false &&
                  (catActionNotice.blockedCategory.active_incidents_count ?? 0) === 0 && (
                  <button
                    type="button"
                    onClick={() => {
                      const targetCat = catActionNotice.blockedCategory!;
                      toggleCategoryStatus.mutate(
                        { id: targetCat.id, is_active: false },
                        {
                          onSuccess: () => setCatActionNotice(null),
                          onError: (err: any) => {
                            setCatActionNotice({
                              message:
                                err?.response?.data?.message ||
                                err?.response?.data?.detail ||
                                `Cannot deactivate '${targetCat.name}'.`,
                            });
                          },
                        }
                      );
                    }}
                    className="px-3 py-1.5 rounded-lg bg-amber-600 hover:bg-amber-700 text-white font-bold text-xs cursor-pointer"
                  >
                    Deactivate Instead
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setCatActionNotice(null)}
                  className="px-2.5 py-1.5 rounded-lg border border-amber-300 bg-white hover:bg-amber-100 text-amber-900 font-semibold text-xs cursor-pointer"
                >
                  Dismiss
                </button>
              </div>
            </div>
          )}

          <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
            {paginatedCategories.map((cat) => (
              <div key={cat.id} className={`bg-white rounded-lg p-5 border shadow-sm space-y-4 min-w-0 ${cat.is_active === false ? "border-slate-200 opacity-75 bg-slate-50/50" : "border-slate-200"}`}>
                <div className="flex items-start justify-between border-b border-slate-100 pb-3 gap-3 min-w-0">
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2 min-w-0 flex-wrap">
                      <span className="font-extrabold text-slate-900 text-[15px] truncate" title={cat.name}>
                        {cat.name}
                      </span>
                      <span className={`text-[10px] font-bold uppercase px-2 py-0.5 rounded-full shrink-0 ${cat.is_active === false ? "bg-slate-200 text-slate-600" : "bg-emerald-50 text-emerald-700 border border-emerald-200"}`}>
                        {cat.is_active === false ? "Inactive" : "Active"}
                      </span>
                      {(cat.active_incidents_count ?? 0) > 0 && (
                        <span
                          className="text-[10px] font-bold px-2 py-0.5 rounded-full shrink-0 bg-blue-50 text-[#1B45A8] border border-blue-200"
                          title={`Cannot deactivate while ${cat.active_incidents_count} active incident(s) are open`}
                        >
                          {cat.active_incidents_count} Active Incident{cat.active_incidents_count === 1 ? "" : "s"}
                        </span>
                      )}
                    </div>
                    {cat.code && (
                      <span className="text-[11px] text-slate-400 font-semibold block mt-0.5">
                        Code: {cat.code}
                      </span>
                    )}
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0 pt-0.5">
                    {(() => {
                      const hasActiveCatIncidents = cat.is_active !== false && (cat.active_incidents_count ?? 0) > 0;
                      return (
                    <button
                      type="button"
                      role="switch"
                      aria-checked={cat.is_active !== false}
                      aria-label={cat.is_active === false ? `Activate ${cat.name}` : `Deactivate ${cat.name}`}
                      disabled={toggleCategoryStatus.isPending || hasActiveCatIncidents}
                      onClick={() => {
                        setCatActionNotice(null);
                        toggleCategoryStatus.mutate(
                          { id: cat.id, is_active: cat.is_active === false },
                          {
                            onError: (err: any) => {
                              setCatActionNotice({
                                message:
                                  err?.response?.data?.message ||
                                  err?.response?.data?.detail ||
                                  `Cannot update status for '${cat.name}'.`,
                              });
                            },
                          }
                        );
                      }}
                      className={`relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-hidden ${
                        cat.is_active === false ? "bg-slate-300" : "bg-emerald-500"
                      } ${
                        toggleCategoryStatus.isPending || hasActiveCatIncidents
                          ? "opacity-50 cursor-not-allowed"
                          : "cursor-pointer"
                      }`}
                      title={
                        hasActiveCatIncidents
                          ? `Cannot deactivate '${cat.name}' while ${cat.active_incidents_count} active incident(s) exist`
                          : cat.is_active === false
                          ? "Inactive — click to activate category"
                          : "Active — click to deactivate category"
                      }
                    >
                      <span
                        className={`pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow-sm ring-0 transition duration-200 ease-in-out ${
                          cat.is_active === false ? "translate-x-0" : "translate-x-4"
                        }`}
                      />
                    </button>
                      );
                    })()}
                    <button
                      onClick={() => {
                        setCatError("");
                        setEditingCat(cat);
                        setNewCatName(cat.name);
                        setIsAddCatOpen(true);
                      }}
                      className="text-slate-400 hover:text-[#1B45A8] hover:bg-blue-50 p-1.5 rounded-lg transition cursor-pointer"
                      title="Rename category"
                    >
                      <Edit2 className="h-4 w-4" />
                    </button>
                    <button
                      onClick={() => {
                        setCatActionNotice(null);
                        if (confirm(`Are you sure you want to permanently delete category '${cat.name}'?`)) {
                          deleteCategory.mutate(cat.id, {
                            onError: (err: any) => {
                              const msg =
                                err?.response?.data?.message ||
                                err?.response?.data?.detail ||
                                `Failed to delete category '${cat.name}'.`;
                              setCatActionNotice({ message: msg, blockedCategory: cat });
                            }
                          });
                        }
                      }}
                      className="text-slate-400 hover:text-red-600 hover:bg-red-50 p-1.5 rounded-lg transition cursor-pointer"
                      title="Delete category"
                    >
                      <Trash2 className="h-4 w-4" />
                    </button>
                  </div>
                </div>

                {/* Dependent Subcategories Section */}
                <div className="space-y-2">
                  {cat.is_active !== false && !(cat.subcategories || []).some((s) => s.is_active !== false) && (
                    <div className="rounded-md border border-amber-300 bg-amber-50 px-2.5 py-2 text-[11px] font-semibold text-amber-900 flex items-start gap-1.5">
                      <AlertCircle className="h-3.5 w-3.5 text-amber-600 shrink-0 mt-0.5" />
                      <span>Active category requires at least one active subcategory before users can log incidents.</span>
                    </div>
                  )}
                  <div className="flex items-center justify-between">
                    <span className="text-[11px] font-bold uppercase tracking-wider text-slate-500">
                      Subcategories ({(cat.subcategories || []).length})
                    </span>
                    <button
                      type="button"
                      onClick={() => {
                        setSubError("");
                        setEditingSub(null);
                        setSubParentCat(cat);
                        setSubNameInput("");
                        setIsSubModalOpen(true);
                      }}
                      className="inline-flex items-center gap-1 text-[11px] font-bold text-[#1B45A8] hover:text-[#153784] cursor-pointer"
                    >
                      <Plus className="h-3 w-3" /> Add Subcategory
                    </button>
                  </div>
                  {(cat.subcategories || []).length > 0 ? (
                    <div className="space-y-1.5">
                      {(cat.subcategories || []).map((sub) => (
                        <div key={sub.id} className="flex items-center justify-between gap-2 rounded-md border border-slate-100 bg-slate-50/70 px-2.5 py-1.5 text-xs">
                          <div className="flex items-center gap-2 min-w-0">
                            <span className={`font-semibold truncate ${sub.is_active === false ? "text-slate-400 line-through" : "text-slate-800"}`}>
                              {sub.name}
                            </span>
                            {sub.is_active === false && (
                              <span className="text-[10px] font-bold text-slate-500 bg-slate-200 px-1.5 py-0.2 rounded">Inactive</span>
                            )}
                            {(sub.active_incidents_count ?? 0) > 0 && (
                              <span
                                className="text-[10px] font-bold text-[#1B45A8] bg-blue-50 border border-blue-200 px-1.5 py-0.2 rounded shrink-0"
                                title={`${sub.active_incidents_count} active incident(s)`}
                              >
                                {sub.active_incidents_count} open
                              </span>
                            )}
                          </div>
                          <div className="flex items-center gap-1.5 shrink-0">
                            {(() => {
                              const hasActiveSubIncidents = sub.is_active !== false && (sub.active_incidents_count ?? 0) > 0;
                              return (
                            <button
                              type="button"
                              role="switch"
                              aria-checked={sub.is_active !== false}
                              aria-label={sub.is_active === false ? `Activate ${sub.name}` : `Deactivate ${sub.name}`}
                              disabled={toggleSubCategoryStatus.isPending || hasActiveSubIncidents}
                              onClick={() => {
                                setCatActionNotice(null);
                                toggleSubCategoryStatus.mutate(
                                  { subcategoryId: sub.id, is_active: sub.is_active === false },
                                  {
                                    onError: (err: any) => {
                                      setCatActionNotice({
                                        message:
                                          err?.response?.data?.message ||
                                          err?.response?.data?.detail ||
                                          `Cannot update status for subcategory '${sub.name}'.`,
                                        blockedCategory: cat,
                                      });
                                    },
                                  }
                                );
                              }}
                              className={`relative inline-flex h-4 w-7 shrink-0 items-center rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-hidden ${
                                sub.is_active === false ? "bg-slate-300" : "bg-emerald-500"
                              } ${
                                toggleSubCategoryStatus.isPending || hasActiveSubIncidents
                                  ? "opacity-50 cursor-not-allowed"
                                  : "cursor-pointer"
                              }`}
                              title={
                                hasActiveSubIncidents
                                  ? `Cannot deactivate '${sub.name}' while ${sub.active_incidents_count} active incident(s) exist`
                                  : sub.is_active === false
                                  ? "Inactive — click to activate subcategory"
                                  : "Active — click to deactivate subcategory"
                              }
                            >
                              <span
                                className={`pointer-events-none inline-block h-3 w-3 transform rounded-full bg-white shadow-sm ring-0 transition duration-200 ease-in-out ${
                                  sub.is_active === false ? "translate-x-0" : "translate-x-3"
                                }`}
                              />
                            </button>
                              );
                            })()}
                            <button
                              type="button"
                              onClick={() => {
                                setSubError("");
                                setSubParentCat(cat);
                                setEditingSub(sub);
                                setSubNameInput(sub.name);
                                setIsSubModalOpen(true);
                              }}
                              className="text-slate-400 hover:text-[#1B45A8] p-1 rounded cursor-pointer"
                              title="Rename subcategory"
                            >
                              <Edit2 className="h-3.5 w-3.5" />
                            </button>
                            <button
                              type="button"
                              onClick={() => {
                                if (confirm(`Delete subcategory '${sub.name}'?`)) {
                                  deleteSubCategory.mutate(sub.id, {
                                    onError: (err: any) => {
                                      setCatActionNotice({
                                        message: err?.response?.data?.message || err?.response?.data?.detail || `Cannot delete subcategory '${sub.name}'.`,
                                      });
                                    }
                                  });
                                }
                              }}
                              className="text-slate-400 hover:text-red-600 p-1 rounded cursor-pointer"
                              title="Delete subcategory"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <p className="text-[11px] text-slate-400 italic">No subcategories configured.</p>
                  )}
                </div>
              </div>
            ))}
          </div>

          {totalCategories > 0 && (
            <div className="bg-white rounded-lg border border-slate-200 overflow-hidden shadow-xs [&>div]:border-t-0">
              <PaginationControl
                currentPage={catPage}
                totalPages={totalCatPages}
                totalCount={totalCategories}
                pageSize={catPageSize}
                onPageChange={setCatPage}
                onPageSizeChange={(newSize) => {
                  setCatPageSize(newSize);
                  setCatPage(1);
                }}
                pageSizeOptions={[6, 10, 20, 50]}
                itemLabel="categories"
              />
            </div>
          )}
        </div>
      )}

      {/* ADD / EDIT CATEGORY MODAL */}
      {isAddCatOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-gray-900/60 backdrop-blur-sm p-4">
          <div className="bg-white rounded-lg max-w-[460px] w-full p-6 shadow-2xl space-y-4 border border-gray-100">
            <div className="flex items-center justify-between border-b border-gray-100 pb-3">
              <h3 className="text-[15px] font-bold text-gray-900">
                {editingCat ? "Edit Category" : "Add Category"}
              </h3>
              <button
                onClick={() => {
                  setCatError("");
                  setEditingCat(null);
                  setIsAddCatOpen(false);
                }}
                className="text-gray-400 hover:text-gray-600"
              >
                <X className="h-5 w-5" />
              </button>
            </div>
            <form onSubmit={handleSaveCategory} className="space-y-4 text-[13px]">
              {catError && (
                <div className="p-3 bg-red-50 border border-red-200 text-red-700 text-xs font-semibold rounded-lg flex items-center gap-2">
                  <AlertCircle className="h-4 w-4 shrink-0 text-red-500" />
                  <span>{catError}</span>
                </div>
              )}
              <div>
                <div className="flex justify-between items-center mb-1">
                  <label className="block text-[13px] font-bold uppercase tracking-wider text-gray-700">
                    Category Name <span className="text-red-500">*</span>
                  </label>
                  <span className="text-[11px] font-semibold text-slate-400">
                    {newCatName.length}/100
                  </span>
                </div>
                <input
                  type="text"
                  required
                  maxLength={100}
                  placeholder="e.g. Network Issues"
                  value={newCatName}
                  onChange={(e) => {
                    setNewCatName(e.target.value.slice(0, 100));
                    if (catError) setCatError("");
                  }}
                  className="w-full rounded-lg border border-gray-300 px-3.5 py-2 text-[13px] text-gray-900 focus:border-brand-500 focus:outline-none"
                />
              </div>
              {!editingCat && (
                <div>
                  <div className="flex justify-between items-center mb-1">
                    <label className="block text-[13px] font-bold uppercase tracking-wider text-gray-700">
                      Initial Active Subcategory <span className="text-red-500">*</span>
                    </label>
                    <span className="text-[11px] font-semibold text-slate-400">
                      {initialSubcatName.length}/100
                    </span>
                  </div>
                  <input
                    type="text"
                    required
                    maxLength={100}
                    placeholder="e.g. Corporate VPN"
                    value={initialSubcatName}
                    onChange={(e) => {
                      setInitialSubcatName(e.target.value.slice(0, 100));
                      if (catError) setCatError("");
                    }}
                    className="w-full rounded-lg border border-gray-300 px-3.5 py-2 text-[13px] text-gray-900 focus:border-brand-500 focus:outline-none"
                  />
                  <p className="mt-1 text-[11px] text-slate-500">
                    Every active category requires at least one active subcategory.
                  </p>
                </div>
              )}
              <div className="pt-3 flex justify-end gap-2 border-t border-gray-100">
                <button
                  type="button"
                  onClick={() => {
                    setCatError("");
                    setEditingCat(null);
                    setIsAddCatOpen(false);
                  }}
                  className="rounded-lg border border-gray-300 px-4 py-2 text-[13px] font-bold text-gray-700 hover:bg-gray-50 cursor-pointer"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={createCategory.isPending || updateCategory.isPending}
                  className="rounded-lg bg-brand-600 px-4 py-2 text-[13px] font-bold text-white hover:bg-brand-500 cursor-pointer disabled:opacity-60"
                >
                  {editingCat
                    ? updateCategory.isPending
                      ? "Saving..."
                      : "Save Changes"
                    : createCategory.isPending
                    ? "Creating..."
                    : "Create Category"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
      {/* ADD / EDIT SUBCATEGORY MODAL */}
      {isSubModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-gray-900/60 backdrop-blur-sm p-4">
          <div className="bg-white rounded-lg max-w-[440px] w-full p-6 shadow-2xl space-y-4 border border-gray-100">
            <div className="flex items-center justify-between border-b border-gray-100 pb-3">
              <h3 className="text-[15px] font-bold text-gray-900">
                {editingSub ? "Rename Subcategory" : `Add Subcategory (${subParentCat?.name || ""})`}
              </h3>
              <button
                onClick={() => {
                  setSubError("");
                  setEditingSub(null);
                  setSubParentCat(null);
                  setIsSubModalOpen(false);
                }}
                className="text-gray-400 hover:text-gray-600"
              >
                <X className="h-5 w-5" />
              </button>
            </div>
            <form onSubmit={handleSaveSubcategory} className="space-y-4 text-[13px]">
              {subError && (
                <div className="p-3 bg-red-50 border border-red-200 text-red-700 text-xs font-semibold rounded-lg flex items-center gap-2">
                  <AlertCircle className="h-4 w-4 shrink-0 text-red-500" />
                  <span>{subError}</span>
                </div>
              )}
              <div>
                <label className="block text-[13px] font-bold uppercase tracking-wider text-gray-700 mb-1">
                  Subcategory Name <span className="text-red-500">*</span>
                </label>
                <input
                  type="text"
                  required
                  maxLength={100}
                  placeholder="e.g. Corporate VPN"
                  value={subNameInput}
                  onChange={(e) => {
                    setSubNameInput(e.target.value.slice(0, 100));
                    if (subError) setSubError("");
                  }}
                  className="w-full rounded-lg border border-gray-300 px-3.5 py-2 text-[13px] text-gray-900 focus:border-brand-500 focus:outline-none"
                />
              </div>
              <div className="pt-3 flex justify-end gap-2 border-t border-gray-100">
                <button
                  type="button"
                  onClick={() => {
                    setSubError("");
                    setEditingSub(null);
                    setSubParentCat(null);
                    setIsSubModalOpen(false);
                  }}
                  className="rounded-lg border border-gray-300 px-4 py-2 text-[13px] font-bold text-gray-700 hover:bg-gray-50 cursor-pointer"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={createSubCategory.isPending || updateSubCategory.isPending}
                  className="rounded-lg bg-brand-600 px-4 py-2 text-[13px] font-bold text-white hover:bg-brand-500 cursor-pointer disabled:opacity-60"
                >
                  {editingSub ? "Save Changes" : "Create Subcategory"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
