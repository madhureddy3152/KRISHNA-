import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "../lib/api";
import { useAuthStore } from "../store/authStore";

export interface SubCategory {
  id: string;
  category_id: string;
  name: string;
  code?: string;
  description?: string;
  is_active: boolean;
  display_order: number;
  active_incidents_count?: number;
}

export interface Category {
  id: string;
  name: string;
  code?: string;
  description?: string;
  is_active: boolean;
  display_order: number;
  active_incidents_count?: number;
  subcategories: SubCategory[];
}

export interface PaginatedCategories {
  items: Category[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

export function useCategories(includeInactive = false, customerId?: string) {
  const user = useAuthStore((s) => s.user);
  return useQuery<Category[]>({
    queryKey: ["categories", user?.id, user?.msp_id, user?.customer_id, includeInactive, customerId || ""],
    queryFn: async () => {
      const params = new URLSearchParams({ include_inactive: String(includeInactive) });
      if (customerId) params.set("customer_id", customerId);
      const res = await api.get(`/categories?${params.toString()}`);
      if (Array.isArray(res.data)) return res.data;
      if (Array.isArray((res.data as any)?.items)) return (res.data as any).items;
      return [];
    },
  });
}

export function usePaginatedCategories({
  page = 1,
  pageSize = 10,
  search = "",
  includeInactive = true,
}: {
  page?: number;
  pageSize?: number;
  search?: string;
  includeInactive?: boolean;
}) {
  const user = useAuthStore((s) => s.user);
  return useQuery<PaginatedCategories>({
    queryKey: ["categories-paginated", user?.id, user?.msp_id, user?.customer_id, page, pageSize, search, includeInactive],
    queryFn: async () => {
      const params = new URLSearchParams({
        page: String(page),
        page_size: String(pageSize),
        include_inactive: String(includeInactive),
      });
      if (search.trim()) {
        params.append("search", search.trim());
      }
      const res = await api.get(`/categories?${params.toString()}`);
      return res.data;
    },
  });
}

export function useSubCategories(categoryId?: string, includeInactive = false) {
  const user = useAuthStore((s) => s.user);
  return useQuery<SubCategory[]>({
    queryKey: ["subcategories", user?.id, user?.msp_id, user?.customer_id, categoryId, includeInactive],
    queryFn: async () => {
      if (!categoryId) return [];
      const res = await api.get(`/categories/${categoryId}/subcategories?include_inactive=${includeInactive}`);
      return res.data;
    },
    enabled: !!categoryId,
  });
}

const invalidateCategoryDependentQueries = (queryClient: any) => {
  queryClient.invalidateQueries({ queryKey: ["categories"] });
  queryClient.invalidateQueries({ queryKey: ["categories-paginated"] });
  queryClient.invalidateQueries({ queryKey: ["subcategories"] });
  queryClient.invalidateQueries({ queryKey: ["incidents"] });
  queryClient.invalidateQueries({ queryKey: ["assignment-routing-rules"] });
  queryClient.invalidateQueries({ queryKey: ["reports"] });
  queryClient.invalidateQueries({ queryKey: ["reports-summary"] });
  queryClient.invalidateQueries({ queryKey: ["reports-meta"] });
  queryClient.invalidateQueries({ queryKey: ["integrations"] });
};

export function useCreateCategory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (data: Partial<Category> & { initial_subcategory?: string; subcategories?: Array<{ name: string; is_active?: boolean }> }) => {
      const res = await api.post("/categories", data);
      return res.data;
    },
    onSuccess: () => {
      invalidateCategoryDependentQueries(queryClient);
    },
  });
}

export function useUpdateCategory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, updates }: { id: string; updates: Partial<Category> }) => {
      const res = await api.put(`/categories/${id}`, updates);
      return res.data;
    },
    onSuccess: () => {
      invalidateCategoryDependentQueries(queryClient);
    },
  });
}

export function useToggleCategoryStatus() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, is_active }: { id: string; is_active: boolean }) => {
      const res = await api.patch(`/categories/${id}/status`, { is_active });
      return res.data;
    },
    onSuccess: () => {
      invalidateCategoryDependentQueries(queryClient);
    },
  });
}

export function useDeleteCategory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (id: string) => {
      await api.delete(`/categories/${id}`);
    },
    onSuccess: () => {
      invalidateCategoryDependentQueries(queryClient);
    },
  });
}

export function useCreateSubCategory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ categoryId, data }: { categoryId: string; data: Partial<SubCategory> }) => {
      const res = await api.post(`/categories/${categoryId}/subcategories`, data);
      return res.data;
    },
    onSuccess: () => {
      invalidateCategoryDependentQueries(queryClient);
    },
  });
}

export function useUpdateSubCategory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ subcategoryId, updates }: { subcategoryId: string; updates: Partial<SubCategory> }) => {
      const res = await api.put(`/categories/subcategories/${subcategoryId}`, updates);
      return res.data;
    },
    onSuccess: () => {
      invalidateCategoryDependentQueries(queryClient);
    },
  });
}

export function useToggleSubCategoryStatus() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ subcategoryId, is_active }: { subcategoryId: string; is_active: boolean }) => {
      const res = await api.patch(`/categories/subcategories/${subcategoryId}/status`, { is_active });
      return res.data;
    },
    onSuccess: () => {
      invalidateCategoryDependentQueries(queryClient);
    },
  });
}

export function useDeleteSubCategory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (subcategoryId: string) => {
      await api.delete(`/categories/subcategories/${subcategoryId}`);
    },
    onSuccess: () => {
      invalidateCategoryDependentQueries(queryClient);
    },
  });
}
