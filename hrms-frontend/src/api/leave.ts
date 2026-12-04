import http from './request'

/**
 * 请假接口。
 *
 * 员工端负责提交、查看和撤销；经理端负责查看待审批、审批历史和执行审批。
 * 所有状态变化都由后端校验，前端只根据状态控制按钮显示。
 */

export type LeaveStatus =
  | 'pending'
  | 'approved'
  | 'rejected'
  | 'cancelled'

export interface LeaveRecord {
  id: number
  user_id: number
  user_name?: string | null
  department?: string | null
  leave_type_id: number
  leave_type_name?: string | null
  leave_type_is_paid?: boolean | null
  start_date: string
  end_date: string
  reason: string
  status: LeaveStatus
  approver_id?: number | null
  approver_name?: string | null
  approve_comment?: string | null
  approve_time?: string | null
  created_at: string
}

export interface LeaveCreatePayload {
  leave_type_id: number
  start_date: string
  end_date: string
  reason: string
}

export interface LeaveReviewPayload {
  comment?: string | null
}

/**
 * 假期余额（v1.5 新增，口径由后端统一给出）。
 * total_days / remaining_days 为 null 表示该假种不限额度。
 */
export interface LeaveBalance {
  leave_type_id: number
  code: string
  leave_type: string
  is_paid: boolean
  year: number
  total_days: number | null
  used_days: number
  pending_days: number
  remaining_days: number | null
}

// ---------- 员工请假 ----------

export function createLeave(
  data: LeaveCreatePayload,
): Promise<LeaveRecord> {
  return http.post<LeaveRecord>('/leave', data)
}

export function getMyLeaves(
  status?: LeaveStatus,
): Promise<LeaveRecord[]> {
  return http.get<LeaveRecord[]>('/leave/my', {
    params: { status },
  })
}

/** 查询本人各类假期的年度额度与剩余天数。 */
export function getMyLeaveBalance(
  year?: number,
): Promise<LeaveBalance[]> {
  return http.get<LeaveBalance[]>('/leave/balance', {
    params: { year },
  })
}

export function cancelLeave(
  id: number,
): Promise<{ message: string; id: number }> {
  return http.put(`/leave/${id}/cancel`)
}

// ---------- 经理审批 ----------

export function getPendingLeaves(): Promise<LeaveRecord[]> {
  return http.get<LeaveRecord[]>('/manager/leave/pending')
}

export function getLeaveHistory(): Promise<LeaveRecord[]> {
  return http.get<LeaveRecord[]>('/manager/leave/history')
}

export function approveLeave(
  id: number,
  data: LeaveReviewPayload,
): Promise<LeaveRecord> {
  return http.put<LeaveRecord>(`/manager/leave/${id}/approve`, data)
}

export function rejectLeave(
  id: number,
  data: LeaveReviewPayload,
): Promise<LeaveRecord> {
  return http.put<LeaveRecord>(`/manager/leave/${id}/reject`, data)
}
