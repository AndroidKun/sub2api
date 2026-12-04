package admin

import (
	"strconv"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/model"
	"github.com/Wei-Shaw/sub2api/internal/pkg/response"
	"github.com/Wei-Shaw/sub2api/internal/repository"
	"github.com/gin-gonic/gin"
)

// ListingHandler 处理收录站管理的 HTTP 请求
type ListingHandler struct {
	repo *repository.ListingRepository
}

// NewListingHandler 创建收录站处理器
func NewListingHandler(repo *repository.ListingRepository) *ListingHandler {
	return &ListingHandler{repo: repo}
}

// CreateListingSiteRequest 创建收录站请求
type CreateListingSiteRequest struct {
	Name      string  `json:"name" binding:"required"`
	URL       string  `json:"url" binding:"required"`
	SubmitURL string  `json:"submit_url"`
	Category  string  `json:"category"`
	RefCode   string  `json:"ref_code"`
	Priority  int     `json:"priority"`
	Notes     string  `json:"notes"`
}

// UpdateListingSiteRequest 更新收录站请求
type UpdateListingSiteRequest struct {
	Name           *string    `json:"name"`
	URL            *string    `json:"url"`
	SubmitURL      *string    `json:"submit_url"`
	Category       *string    `json:"category"`
	Status         *string    `json:"status"`
	RefCode        *string    `json:"ref_code"`
	Priority       *int       `json:"priority"`
	SubmissionDate *time.Time `json:"submission_date"`
	ApprovalDate   *time.Time `json:"approval_date"`
	Notes          *string    `json:"notes"`
}

// ListSites 获取收录站列表
// GET /api/v1/admin/listings
func (h *ListingHandler) ListSites(c *gin.Context) {
	category := c.Query("category")
	status := c.Query("status")
	page, _ := strconv.Atoi(c.DefaultQuery("page", "1"))
	pageSize, _ := strconv.Atoi(c.DefaultQuery("page_size", "20"))

	if page < 1 {
		page = 1
	}
	if pageSize < 1 || pageSize > 100 {
		pageSize = 20
	}

	sites, total, err := h.repo.ListSites(c.Request.Context(), category, status, page, pageSize)
	if err != nil {
		response.InternalError(c, "Failed to list sites: "+err.Error())
		return
	}

	response.Success(c, gin.H{
		"sites": sites,
		"total": total,
		"page":  page,
		"page_size": pageSize,
	})
}

// GetSiteByID 根据ID获取收录站
// GET /api/v1/admin/listings/:id
func (h *ListingHandler) GetSiteByID(c *gin.Context) {
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil {
		response.BadRequest(c, "Invalid site ID")
		return
	}

	site, err := h.repo.GetSiteByID(c.Request.Context(), id)
	if err != nil {
		response.NotFound(c, "Site not found")
		return
	}

	response.Success(c, site)
}

// CreateSite 创建收录站
// POST /api/v1/admin/listings
func (h *ListingHandler) CreateSite(c *gin.Context) {
	var req CreateListingSiteRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		response.BadRequest(c, "Invalid request: "+err.Error())
		return
	}

	site := &model.ListingSite{
		Name:      req.Name,
		URL:       req.URL,
		SubmitURL: req.SubmitURL,
		Category:  req.Category,
		RefCode:   req.RefCode,
		Priority:  req.Priority,
		Notes:     req.Notes,
		Status:    "pending",
	}

	if err := site.Validate(); err != nil {
		response.BadRequest(c, err.Error())
		return
	}

	if err := h.repo.CreateSite(c.Request.Context(), site); err != nil {
		response.InternalError(c, "Failed to create site: "+err.Error())
		return
	}

	response.Success(c, site)
}

// UpdateSite 更新收录站
// PUT /api/v1/admin/listings/:id
func (h *ListingHandler) UpdateSite(c *gin.Context) {
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil {
		response.BadRequest(c, "Invalid site ID")
		return
	}

	site, err := h.repo.GetSiteByID(c.Request.Context(), id)
	if err != nil {
		response.NotFound(c, "Site not found")
		return
	}

	var req UpdateListingSiteRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		response.BadRequest(c, "Invalid request: "+err.Error())
		return
	}

	if req.Name != nil {
		site.Name = *req.Name
	}
	if req.URL != nil {
		site.URL = *req.URL
	}
	if req.SubmitURL != nil {
		site.SubmitURL = *req.SubmitURL
	}
	if req.Category != nil {
		site.Category = *req.Category
	}
	if req.Status != nil {
		site.Status = *req.Status
	}
	if req.RefCode != nil {
		site.RefCode = *req.RefCode
	}
	if req.Priority != nil {
		site.Priority = *req.Priority
	}
	if req.SubmissionDate != nil {
		site.SubmissionDate = req.SubmissionDate
	}
	if req.ApprovalDate != nil {
		site.ApprovalDate = req.ApprovalDate
	}
	if req.Notes != nil {
		site.Notes = *req.Notes
	}

	if err := site.Validate(); err != nil {
		response.BadRequest(c, err.Error())
		return
	}

	if err := h.repo.UpdateSite(c.Request.Context(), site); err != nil {
		response.InternalError(c, "Failed to update site: "+err.Error())
		return
	}

	response.Success(c, site)
}

// DeleteSite 删除收录站
// DELETE /api/v1/admin/listings/:id
func (h *ListingHandler) DeleteSite(c *gin.Context) {
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil {
		response.BadRequest(c, "Invalid site ID")
		return
	}

	if err := h.repo.DeleteSite(c.Request.Context(), id); err != nil {
		response.InternalError(c, "Failed to delete site: "+err.Error())
		return
	}

	response.Success(c, gin.H{"ok": true})
}

// CreateSubmissionRequest 创建提交记录请求
type CreateSubmissionRequest struct {
	SiteID           int64  `json:"site_id" binding:"required"`
	Submitter        string `json:"submitter"`
	SubmissionMethod string `json:"submission_method"`
	ScreenshotURL    string `json:"screenshot_url"`
	ResponseText     string `json:"response_text"`
	Result           string `json:"result"`
}

// CreateSubmission 记录提交动作
// POST /api/v1/admin/listings/:id/submissions
func (h *ListingHandler) CreateSubmission(c *gin.Context) {
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil {
		response.BadRequest(c, "Invalid site ID")
		return
	}

	var req CreateSubmissionRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		response.BadRequest(c, "Invalid request: "+err.Error())
		return
	}

	submission := &model.ListingSubmission{
		SiteID:           id,
		SubmitTime:       time.Now(),
		Submitter:        req.Submitter,
		SubmissionMethod: req.SubmissionMethod,
		ScreenshotURL:    req.ScreenshotURL,
		ResponseText:     req.ResponseText,
		Result:           req.Result,
	}

	if submission.Result == "" {
		submission.Result = "waiting"
	}

	if err := h.repo.CreateSubmission(c.Request.Context(), submission); err != nil {
		response.InternalError(c, "Failed to create submission: "+err.Error())
		return
	}

	response.Success(c, submission)
}

// ListSubmissions 查看提交历史
// GET /api/v1/admin/listings/:id/submissions
func (h *ListingHandler) ListSubmissions(c *gin.Context) {
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil {
		response.BadRequest(c, "Invalid site ID")
		return
	}

	submissions, err := h.repo.ListSubmissionsBySiteID(c.Request.Context(), id)
	if err != nil {
		response.InternalError(c, "Failed to list submissions: "+err.Error())
		return
	}

	response.Success(c, submissions)
}

// GetStats 获取统计数据
// GET /api/v1/admin/listings/stats
func (h *ListingHandler) GetStats(c *gin.Context) {
	stats, err := h.repo.GetStats(c.Request.Context())
	if err != nil {
		response.InternalError(c, "Failed to get stats: "+err.Error())
		return
	}

	topSites, err := h.repo.GetTopSites(c.Request.Context(), 10)
	if err == nil {
		stats["top_sites"] = topSites
	}

	dailyTrend, err := h.repo.GetDailyTrend(c.Request.Context(), 30)
	if err == nil {
		stats["daily_trend"] = dailyTrend
	}

	response.Success(c, stats)
}

// ListReferrals 查询某站点的来源明细
// GET /api/v1/admin/listings/:id/referrals
func (h *ListingHandler) ListReferrals(c *gin.Context) {
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil {
		response.BadRequest(c, "Invalid site ID")
		return
	}

	page, _ := strconv.Atoi(c.DefaultQuery("page", "1"))
	pageSize, _ := strconv.Atoi(c.DefaultQuery("page_size", "50"))

	if page < 1 {
		page = 1
	}
	if pageSize < 1 || pageSize > 200 {
		pageSize = 50
	}

	referrals, total, err := h.repo.ListReferralsBySiteID(c.Request.Context(), id, page, pageSize)
	if err != nil {
		response.InternalError(c, "Failed to list referrals: "+err.Error())
		return
	}

	response.Success(c, gin.H{
		"referrals": referrals,
		"total":     total,
		"page":      page,
		"page_size": pageSize,
	})
}

// TrackVisitRequest 追踪访问请求
type TrackVisitRequest struct {
	RefCode    string `json:"ref_code" binding:"required"`
	UtmSource  string `json:"utm_source"`
	UtmMedium  string `json:"utm_medium"`
	LandingURL string `json:"landing_url"`
	UserAgent  string `json:"user_agent"`
	Referer    string `json:"referer"`
}

// TrackVisit 公开接口：记录访问
// POST /api/track/referral
func (h *ListingHandler) TrackVisit(c *gin.Context) {
	var req TrackVisitRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		response.BadRequest(c, "Invalid request: "+err.Error())
		return
	}

	// IP哈希
	ipHash := repository.HashIP(c.ClientIP())

	// 24小时去重
	exists, _ := h.repo.HasRecentVisit(c.Request.Context(), ipHash, req.RefCode, 24*time.Hour)
	if exists {
		response.Success(c, gin.H{"ok": true, "deduplicated": true})
		return
	}

	// 解析站点ID
	siteID := h.repo.ResolveSiteIDByRefCode(c.Request.Context(), req.RefCode)

	referral := &model.ListingReferral{
		SiteID:     siteID,
		RefCode:    req.RefCode,
		UtmSource:  req.UtmSource,
		UtmMedium:  req.UtmMedium,
		VisitorIP:  ipHash,
		LandingURL: req.LandingURL,
		UserAgent:  req.UserAgent,
		Referer:    req.Referer,
		VisitTime:  time.Now(),
	}

	if err := h.repo.CreateReferral(c.Request.Context(), referral); err != nil {
		response.InternalError(c, "Failed to track visit: "+err.Error())
		return
	}

	response.Success(c, gin.H{"ok": true})
}
