/**
 * Admin Listings API endpoints
 * Handles AI directory listing management and referral tracking
 */

import { apiClient } from '../client'

export interface ListingSite {
  id: number
  name: string
  url: string
  submit_url: string
  category: string
  status: 'pending' | 'submitted' | 'approved' | 'rejected'
  ref_code: string
  priority: number
  submission_date?: string | null
  approval_date?: string | null
  notes: string
  created_at: string
  updated_at: string
}

export interface ListingSubmission {
  id: number
  site_id: number
  submit_time: string
  submitter: string
  submission_method: string
  screenshot_url: string
  response_text: string
  result: 'waiting' | 'success' | 'failed'
  created_at: string
}

export interface ListingReferral {
  id: number
  site_id?: number | null
  ref_code: string
  visitor_ip: string
  landing_url: string
  user_agent: string
  referer: string
  visit_time: string
}

export interface ListSitesParams {
  category?: string
  status?: string
  page?: number
  page_size?: number
}

export interface ListSitesResponse {
  sites: ListingSite[]
  total: number
  page: number
  page_size: number
}

export interface CreateSiteRequest {
  name: string
  url: string
  submit_url?: string
  category?: string
  status?: string
  ref_code?: string
  priority?: number
  notes?: string
}

export interface UpdateSiteRequest extends CreateSiteRequest {
  submission_date?: string | null
  approval_date?: string | null
}

export interface TopSiteStats {
  site_id: number
  site_name: string
  ref_code: string
  visits: number
}

export interface DailyReferralStats {
  date: string
  visits: number
}

export interface StatsResponse {
  total_sites: number
  pending_sites: number
  submitted_sites: number
  approved_sites: number
  rejected_sites: number
  total_referrals: number
  unique_referrals: number
  top_sites?: TopSiteStats[]
  daily_trend?: DailyReferralStats[]
}

export async function listSites(params?: ListSitesParams): Promise<ListSitesResponse> {
  const { data } = await apiClient.get<ListSitesResponse>('/admin/listings', { params })
  return data
}

export async function getSite(id: number): Promise<ListingSite> {
  const { data } = await apiClient.get<ListingSite>(`/admin/listings/${id}`)
  return data
}

export async function createSite(site: CreateSiteRequest): Promise<ListingSite> {
  const { data } = await apiClient.post<ListingSite>('/admin/listings', site)
  return data
}

export async function updateSite(id: number, site: UpdateSiteRequest): Promise<ListingSite> {
  const { data } = await apiClient.put<ListingSite>(`/admin/listings/${id}`, site)
  return data
}

export async function deleteSite(id: number): Promise<void> {
  await apiClient.delete(`/admin/listings/${id}`)
}

export async function getSubmissions(siteId: number): Promise<ListingSubmission[]> {
  const { data } = await apiClient.get<{ submissions: ListingSubmission[] }>(
    `/admin/listings/${siteId}/submissions`
  )
  return data.submissions ?? []
}

export async function createSubmission(
  siteId: number,
  submission: { submit_time: string; submitter?: string; submission_method?: string; screenshot_url?: string; response_text?: string; result?: string }
): Promise<ListingSubmission> {
  const { data } = await apiClient.post<ListingSubmission>(
    `/admin/listings/${siteId}/submissions`,
    submission
  )
  return data
}

export async function getReferrals(
  siteId: number,
  page = 1,
  pageSize = 50
): Promise<{ referrals: ListingReferral[]; total: number }> {
  const { data } = await apiClient.get<{ referrals: ListingReferral[]; total: number }>(
    `/admin/listings/${siteId}/referrals`,
    { params: { page, page_size: pageSize } }
  )
  return data
}

export async function getStats(): Promise<StatsResponse> {
  const { data } = await apiClient.get<StatsResponse>('/admin/listings/stats')
  return data
}
