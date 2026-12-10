import type { AuthUser } from "../store/authStore";

export interface UserTierInfo {
  roleKey: string;
  tierLabel: string;
  isPlatformAdmin: boolean;
  isMspUser: boolean;
  isCustomerAdmin: boolean;
  isEmployee: boolean;
  isL1Agent: boolean;
  isL2Engineer: boolean;
  isL3Engineer: boolean;
  isManager: boolean;
  isProblemManager: boolean;
  isProblemAgent: boolean;
  isIncidentManager: boolean;
  isIncidentAgent: boolean;
  isAdmin: boolean;
  isEndUser: boolean;
  isUser: boolean;
}

const EMPTY: UserTierInfo = {
  roleKey: "user",
  tierLabel: "End User",
  isPlatformAdmin: false,
  isMspUser: false,
  isCustomerAdmin: false,
  isEmployee: true,
  isL1Agent: false,
  isL2Engineer: false,
  isL3Engineer: false,
  isManager: false,
  isProblemManager: false,
  isProblemAgent: false,
  isIncidentManager: false,
  isIncidentAgent: false,
  isAdmin: false,
  isEndUser: true,
  isUser: true,
};

export function getUserTierInfo(user: AuthUser | null | undefined): UserTierInfo {
  if (!user) return EMPTY;

  const rawRole = (user.role || "").toLowerCase().trim();
  const role = rawRole.replace(/[\s_-]+/g, ""); // "customer_admin", "customer admin", "customeradmin" -> "customeradmin"
  const supportLevel = (user.support_level || "").toLowerCase().trim();
  const groupName = (user.group_name || "").toLowerCase().trim();
  const roleType = (user.role_type || "").toLowerCase().trim();

  const isCustomerScoped = !!user.customer_id || !!user.customer_slug || roleType === "customer";

  const moduleRoles: string[] = Array.isArray((user as any).module_roles)
    ? (user as any).module_roles.map((r: string) => String(r).toLowerCase().replace(/[\s_-]+/g, ""))
    : [];

  // In this application there is no platform admin / super admin / platform related user
  const isPlatformAdmin = false;

  // Customer Admin = role is customeradmin OR (isCustomerScoped AND role is admin / administrator / mspadmin)
  // roleType === "customer" alone is NOT sufficient — must also have an admin-level role
  const isCustomerAdmin = (
    role === "customeradmin" ||
    (roleType === "customer" && (
      role === "admin" ||
      role === "administrator" ||
      role === "mspadmin" ||
      role === "customeradmin"
    )) ||
    (isCustomerScoped && (
      role === "admin" ||
      role === "administrator" ||
      role === "mspadmin"
    ))
  );

  const knownOperationalRoles = [
    "problemmanager", "problem_manager", "problemagent", "problemagentl1", "problemagentl2", "problemagentl3",
    "problem_agent", "problem_agent_l1", "problem_agent_l2", "problem_agent_l3",
    "manager", "itsmmanager", "incidentmanager", "mspmanager", "supportmanager", "deptmanager",
    "l1agent", "agent", "itsmagent", "customeragent", "agentl1", "l1",
    "incidentagent", "incidentagentl1", "incidentagentl2", "incidentagentl3",
    "technician", "supportagent", "servicedesk", "l2engineer", "l2", "agentl2",
    "l3engineer", "l3"
  ];

  const isOperationalRole = (
    knownOperationalRoles.includes(role) ||
    rawRole.startsWith("incident_agent_") ||
    rawRole.startsWith("problem_agent_") ||
    role.startsWith("incidentagent") ||
    role.startsWith("problemagent") ||
    Boolean((user as any).assignment_group_id) ||
    Boolean((user as any).problem_assignment_group_id) ||
    Boolean(user.group_name) ||
    Boolean(user.support_level) ||
    moduleRoles.some((r) =>
      knownOperationalRoles.includes(r) ||
      r.startsWith("incidentagent") ||
      r.startsWith("incident_agent_") ||
      r.startsWith("problemagent") ||
      r.startsWith("problem_agent_")
    )
  );

  const isAdminRole = isCustomerAdmin || (
    role === "admin" ||
    role === "mspadmin" ||
    role === "administrator" ||
    role === "itsmadmin" ||
    role === "superadmin" ||
    role === "platformadmin" ||
    role === "tenantadmin"
  );

  const isProblemManagerRole = !isCustomerAdmin && !isAdminRole && (
    role === "problemmanager" ||
    role === "problem_manager" ||
    rawRole === "problem manager" ||
    rawRole === "problem_manager" ||
    rawRole === "problem" ||
    moduleRoles.includes("problemmanager")
  );

  const isProblemAgentRole = !isCustomerAdmin && !isAdminRole && (
    role === "problemagent" ||
    role === "problemagentl1" ||
    role === "problemagentl2" ||
    role === "problemagentl3" ||
    rawRole.includes("problem agent") ||
    rawRole.includes("problem_agent") ||
    moduleRoles.some((r) => r.startsWith("problemagent") || r.startsWith("problem_agent_"))
  );

  const isExplicitUser = !isCustomerAdmin && !isAdminRole && !isProblemManagerRole && !isProblemAgentRole && !isOperationalRole && (
    role === "user" ||
    role === "enduser" ||
    role === "employee" ||
    role === "itsmemployee" ||
    role === "customeruser" ||
    role === "viewer" ||
    roleType === "employee"
  );

  const isManagerRole = !isCustomerAdmin && !isAdminRole && !isProblemManagerRole && !isExplicitUser && (
    role === "manager" ||
    role === "itsmmanager" ||
    role === "incidentmanager" ||
    role === "mspmanager" ||
    role === "supportmanager" ||
    role === "deptmanager" ||
    moduleRoles.includes("manager") ||
    moduleRoles.includes("incidentmanager")
  );

  const isL3Role = !isCustomerAdmin && !isAdminRole && !isProblemManagerRole && !isProblemAgentRole && !isManagerRole && !isExplicitUser && (
    role === "l3engineer" || role === "l3" || role === "incidentagentl3" ||
    supportLevel.includes("l3") || groupName.includes("l3") ||
    moduleRoles.includes("incidentagentl3") || moduleRoles.includes("l3engineer")
  );
  const isL2Role = !isCustomerAdmin && !isAdminRole && !isProblemManagerRole && !isProblemAgentRole && !isManagerRole && !isL3Role && !isExplicitUser && (
    role === "l2engineer" || role === "l2" || role === "agentl2" || role === "incidentagentl2" ||
    supportLevel.includes("l2") || groupName.includes("l2") ||
    moduleRoles.includes("incidentagentl2") || moduleRoles.includes("l2engineer")
  );
  const isL1Role = !isCustomerAdmin && !isAdminRole && !isProblemManagerRole && !isProblemAgentRole && !isManagerRole && !isL3Role && !isL2Role && !isExplicitUser && (
    role === "l1agent" || role === "agent" || role === "itsmagent" || role === "customeragent" ||
    role === "agentl1" || role === "l1" || role === "incidentagentl1" || role === "incidentagent" ||
    role === "technician" || role === "supportagent" || role === "servicedesk" ||
    supportLevel.includes("l1") || supportLevel.includes("agent") || groupName.includes("l1") || groupName.includes("support") ||
    moduleRoles.includes("incidentagentl1") || moduleRoles.includes("l1agent") ||
    role.startsWith("incidentagent") || rawRole.startsWith("incident_agent_") ||
    moduleRoles.some((r) => r.startsWith("incidentagent") || r.startsWith("incident_agent_")) ||
    isOperationalRole
  );

  const isAgentOrSupport = isProblemManagerRole || isProblemAgentRole || isL3Role || isL2Role || isL1Role || isManagerRole;
  // Default fallback: any unrecognized role resolves to Employee / End User
  const isEmployee = !isCustomerAdmin && !isAdminRole && !isAgentOrSupport;

  // isMspUser = true ONLY for pure MSP-side staff with NO customer_id.
  // Users with customer_id are customer-context agents (even if they also have msp_id).
  const isMspUser = !user.customer_id && !isCustomerScoped && !isCustomerAdmin && !isEmployee;

  // Cross-role resolution from module_roles
  const hasIncidentRoleInModules = moduleRoles.some((r) => r.startsWith("incident") || r.includes("agent") || r.includes("manager") || r.includes("engineer"));
  const hasProblemRoleInModules = moduleRoles.some((r) => r.startsWith("problem"));

  // Customer Admin
  if (isCustomerAdmin) {
    return {
      ...EMPTY,
      roleKey: "customer_admin",
      tierLabel: "Admin",
      isPlatformAdmin: false,
      isMspUser: false,
      isCustomerAdmin: true,
      isEmployee: false,
      isAdmin: true,
      isProblemManager: false,
      isProblemAgent: false,
      isIncidentManager: false,
      isIncidentAgent: false,
      isEndUser: false,
      isUser: false,
    };
  }

  // MSP Admin
  if (isAdminRole) {
    return {
      ...EMPTY,
      roleKey: "admin",
      tierLabel: "Admin",
      isPlatformAdmin: false,
      isMspUser,
      isCustomerAdmin: false,
      isEmployee: false,
      isAdmin: true,
      isProblemManager: false,
      isProblemAgent: false,
      isIncidentManager: false,
      isIncidentAgent: false,
      isEndUser: false,
      isUser: false,
    };
  }

  // MSP / Customer Problem Manager
  if (isProblemManagerRole) {
    return {
      ...EMPTY,
      roleKey: "problem_manager",
      tierLabel: "Problem Manager",
      isPlatformAdmin: false,
      isMspUser: !user.customer_id && !isCustomerScoped,
      isCustomerAdmin: false,
      isEmployee: false,
      isProblemManager: true,
      isProblemAgent: isProblemAgentRole,
      isIncidentManager: moduleRoles.includes("incidentmanager") || moduleRoles.includes("manager"),
      isIncidentAgent: hasIncidentRoleInModules,
      isAdmin: false,
      isEndUser: false,
      isUser: false,
    };
  }

  // Dedicated Problem Agent (L1 / L2 / L3)
  if (isProblemAgentRole) {
    const pAgentLabel = role === "problemagentl3" ? "Problem Agent (L3)" : role === "problemagentl2" ? "Problem Agent (L2)" : "Problem Agent (L1)";
    return {
      ...EMPTY,
      roleKey: "problem_agent",
      tierLabel: pAgentLabel,
      isPlatformAdmin: false,
      isMspUser: !user.customer_id && !isCustomerScoped,
      isCustomerAdmin: false,
      isEmployee: false,
      isProblemAgent: true,
      isProblemManager: moduleRoles.includes("problemmanager"),
      isIncidentManager: moduleRoles.includes("incidentmanager") || moduleRoles.includes("manager"),
      isIncidentAgent: hasIncidentRoleInModules,
      isAdmin: false,
      isEndUser: false,
      isUser: false,
    };
  }

  // Customer Employee / Standard End-User (Self-Service Portal)
  if (isEmployee || isExplicitUser) {
    return {
      ...EMPTY,
      roleKey: "user",
      tierLabel: "User",
      isPlatformAdmin: false,
      isMspUser: false,
      isCustomerAdmin: false,
      isEmployee: true,
      isAdmin: false,
      isEndUser: true,
      isUser: true,
    };
  }

  // Incident Manager
  if (isManagerRole) {
    return {
      ...EMPTY,
      roleKey: "manager",
      tierLabel: "Incident Manager",
      isPlatformAdmin: false,
      isMspUser,
      isCustomerAdmin: false,
      isEmployee: false,
      isManager: true,
      isIncidentManager: true,
      isIncidentAgent: true,
      isProblemManager: moduleRoles.includes("problemmanager"),
      isProblemAgent: hasProblemRoleInModules,
      isAdmin: false,
      isEndUser: false,
      isUser: false,
    };
  }

  if (isL3Role) {
    return {
      ...EMPTY,
      roleKey: "l3_engineer",
      tierLabel: "Incident Agent (L3)",
      isPlatformAdmin: false,
      isMspUser,
      isCustomerAdmin: false,
      isEmployee: false,
      isL3Engineer: true,
      isIncidentAgent: true,
      isProblemAgent: hasProblemRoleInModules,
      isProblemManager: moduleRoles.includes("problemmanager"),
      isAdmin: false,
      isEndUser: false,
      isUser: false,
    };
  }

  if (isL2Role) {
    return {
      ...EMPTY,
      roleKey: "l2_engineer",
      tierLabel: "Incident Agent (L2)",
      isPlatformAdmin: false,
      isMspUser,
      isCustomerAdmin: false,
      isEmployee: false,
      isL2Engineer: true,
      isIncidentAgent: true,
      isProblemAgent: hasProblemRoleInModules,
      isProblemManager: moduleRoles.includes("problemmanager"),
      isAdmin: false,
      isEndUser: false,
      isUser: false,
    };
  }

  if (isL1Role) {
    const customLvl = (user.support_level || (rawRole.startsWith("incident_agent_") ? rawRole.replace("incident_agent_", "") : "")).toUpperCase();
    const dynamicLabel = customLvl ? `Incident Agent (${customLvl})` : "Incident Agent (L1)";
    return {
      ...EMPTY,
      roleKey: rawRole || "l1_agent",
      tierLabel: dynamicLabel,
      isPlatformAdmin: false,
      isMspUser,
      isCustomerAdmin: false,
      isEmployee: false,
      isL1Agent: true,
      isIncidentAgent: true,
      isProblemAgent: hasProblemRoleInModules,
      isProblemManager: moduleRoles.includes("problemmanager"),
      isAdmin: false,
      isEndUser: false,
      isUser: false,
    };
  }

  // Fallback: End User
  return EMPTY;
}

export function formatSlaDisplayName(name?: string | null): string {
  if (!name || name.trim() === "" || name.toLowerCase() === "none") return "None";
  const clean = name.replace(/\s*-\s*P[1-4](\s*-\s*.*)?$/i, "").trim();
  return clean || name.trim();
}

export function getReportingRoleType(
  user: AuthUser | null | undefined
): "msp_admin" | "customer_admin" | "manager" | "agent" | "end_user" {
  if (!user) return "end_user";
  const tier = getUserTierInfo(user);
  if (tier.isCustomerAdmin) return "customer_admin";
  if (tier.isAdmin) return "msp_admin";

  if (tier.isManager || tier.isIncidentManager || tier.isProblemManager) {
    return "manager";
  }

  if (
    tier.isIncidentAgent ||
    tier.isProblemAgent ||
    tier.isL1Agent ||
    tier.isL2Engineer ||
    tier.isL3Engineer
  ) {
    return "agent";
  }

  return "end_user";
}
