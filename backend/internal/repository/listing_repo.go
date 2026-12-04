package repository

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"fmt"
	"time"

	"github.com/Wei-Shaw/sub2api/internal/model"
)

// ListingRepository 收录站数据访问层
type ListingRepository struct {
	db *sql.DB
}

// NewListingRepository 创建收录站仓库
func NewListingRepository(db *sql.DB) *ListingRepository {
	return &ListingRepository{db: db}
}

// EnsureTables 确保数据表存在（PostgreSQL）
func (r *ListingRepository) EnsureTables(ctx context.Context) error {
	stmts := []string{
		`CREATE TABLE IF NOT EXISTS listing_sites (
			id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
			name VARCHAR(100) NOT NULL,
			url VARCHAR(500) NOT NULL,
			submit_url VARCHAR(500) NOT NULL DEFAULT '',
			category VARCHAR(50) NOT NULL DEFAULT 'unknown',
			status VARCHAR(20) NOT NULL DEFAULT 'pending',
			ref_code VARCHAR(50) NOT NULL DEFAULT '',
			priority INT NOT NULL DEFAULT 0,
			submission_date TIMESTAMPTZ,
			approval_date TIMESTAMPTZ,
			notes TEXT NOT NULL DEFAULT '',
			created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
			updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
		)`,
		`CREATE INDEX IF NOT EXISTS idx_listing_sites_status ON listing_sites (status)`,
		`CREATE INDEX IF NOT EXISTS idx_listing_sites_category ON listing_sites (category)`,
		`CREATE UNIQUE INDEX IF NOT EXISTS idx_listing_sites_ref_code ON listing_sites (ref_code) WHERE ref_code <> ''`,
		`CREATE TABLE IF NOT EXISTS listing_submissions (
			id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
			site_id BIGINT NOT NULL REFERENCES listing_sites(id) ON DELETE CASCADE,
			submit_time TIMESTAMPTZ NOT NULL,
			submitter VARCHAR(100) NOT NULL DEFAULT '',
			submission_method VARCHAR(50) NOT NULL DEFAULT '',
			screenshot_url VARCHAR(500) NOT NULL DEFAULT '',
			response_text TEXT NOT NULL DEFAULT '',
			result VARCHAR(20) NOT NULL DEFAULT 'waiting',
			created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
		)`,
		`CREATE INDEX IF NOT EXISTS idx_listing_submissions_site ON listing_submissions (site_id)`,
		`CREATE INDEX IF NOT EXISTS idx_listing_submissions_result ON listing_submissions (result)`,
		`CREATE TABLE IF NOT EXISTS listing_referrals (
			id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
			site_id BIGINT REFERENCES listing_sites(id) ON DELETE SET NULL,
			ref_code VARCHAR(50) NOT NULL DEFAULT '',
			utm_source VARCHAR(100) NOT NULL DEFAULT '',
			utm_medium VARCHAR(100) NOT NULL DEFAULT '',
			visitor_ip VARCHAR(64) NOT NULL DEFAULT '',
			landing_url VARCHAR(1000) NOT NULL DEFAULT '',
			user_agent VARCHAR(500) NOT NULL DEFAULT '',
			referer VARCHAR(1000) NOT NULL DEFAULT '',
			visit_time TIMESTAMPTZ NOT NULL,
			registered_user_id BIGINT,
			registered_at TIMESTAMPTZ
		)`,
		`CREATE INDEX IF NOT EXISTS idx_listing_referrals_site ON listing_referrals (site_id)`,
		`CREATE INDEX IF NOT EXISTS idx_listing_referrals_ref_code ON listing_referrals (ref_code)`,
		`CREATE INDEX IF NOT EXISTS idx_listing_referrals_visit_time ON listing_referrals (visit_time)`,
		`CREATE INDEX IF NOT EXISTS idx_listing_referrals_dedup ON listing_referrals (visitor_ip, ref_code, visit_time)`,
		`CREATE INDEX IF NOT EXISTS idx_listing_referrals_registered_user ON listing_referrals (registered_user_id)`,
	}
	for _, s := range stmts {
		if _, err := r.db.ExecContext(ctx, s); err != nil {
			return fmt.Errorf("listing ensure table failed: %w", err)
		}
	}
	return nil
}

// HashIP 对IP进行哈希处理（隐私友好）
func HashIP(ip string) string {
	h := sha256.Sum256([]byte(ip))
	return hex.EncodeToString(h[:])
}

// nullStr 把空字符串转为 NULL，避免触发 ref_code 唯一索引
func nullStr(s string) interface{} {
	if s == "" {
		return nil
	}
	return s
}

// CreateSite 创建收录站
func (r *ListingRepository) CreateSite(ctx context.Context, site *model.ListingSite) error {
	err := r.db.QueryRowContext(ctx,
		`INSERT INTO listing_sites (name, url, submit_url, category, status, ref_code, priority, notes)
		 VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
		 RETURNING id, created_at, updated_at`,
		site.Name, site.URL, site.SubmitURL, defaultStr(site.Category, "unknown"),
		defaultStr(site.Status, "pending"), nullStr(site.RefCode), site.Priority, site.Notes,
	).Scan(&site.ID, &site.CreatedAt, &site.UpdatedAt)
	return err
}

func defaultStr(s, def string) string {
	if s == "" {
		return def
	}
	return s
}

// UpdateSite 更新收录站
func (r *ListingRepository) UpdateSite(ctx context.Context, site *model.ListingSite) error {
	_, err := r.db.ExecContext(ctx,
		`UPDATE listing_sites SET name=$1, url=$2, submit_url=$3, category=$4, status=$5,
		 ref_code=$6, priority=$7, submission_date=$8, approval_date=$9, notes=$10, updated_at=NOW()
		 WHERE id=$11`,
		site.Name, site.URL, site.SubmitURL, site.Category, site.Status,
		nullStr(site.RefCode), site.Priority, site.SubmissionDate, site.ApprovalDate, site.Notes, site.ID,
	)
	return err
}

// DeleteSite 删除收录站
func (r *ListingRepository) DeleteSite(ctx context.Context, id int64) error {
	_, err := r.db.ExecContext(ctx, `DELETE FROM listing_sites WHERE id=$1`, id)
	return err
}

const siteColumns = `id, name, url, submit_url, category, status, ref_code, priority,
	submission_date, approval_date, notes, created_at, updated_at`

// GetSiteByID 根据ID获取收录站
func (r *ListingRepository) GetSiteByID(ctx context.Context, id int64) (*model.ListingSite, error) {
	row := r.db.QueryRowContext(ctx,
		`SELECT `+siteColumns+` FROM listing_sites WHERE id=$1`, id)
	return scanSite(row)
}

// ListSites 分页查询收录站列表
func (r *ListingRepository) ListSites(ctx context.Context, category, status string, page, pageSize int) ([]*model.ListingSite, int64, error) {
	where := "1=1"
	args := []interface{}{}
	if category != "" {
		args = append(args, category)
		where += fmt.Sprintf(" AND category=$%d", len(args))
	}
	if status != "" {
		args = append(args, status)
		where += fmt.Sprintf(" AND status=$%d", len(args))
	}

	var total int64
	if err := r.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM listing_sites WHERE `+where, args...).Scan(&total); err != nil {
		return nil, 0, err
	}

	args = append(args, pageSize, (page-1)*pageSize)
	rows, err := r.db.QueryContext(ctx,
		fmt.Sprintf(`SELECT %s FROM listing_sites WHERE %s ORDER BY priority DESC, created_at DESC LIMIT $%d OFFSET $%d`,
			siteColumns, where, len(args)-1, len(args)),
		args...)
	if err != nil {
		return nil, 0, err
	}
	defer rows.Close()

	var sites []*model.ListingSite
	for rows.Next() {
		s, err := scanSite(rows)
		if err != nil {
			return nil, 0, err
		}
		sites = append(sites, s)
	}
	return sites, total, rows.Err()
}

// ResolveSiteIDByRefCode 根据RefCode查找站点ID
func (r *ListingRepository) ResolveSiteIDByRefCode(ctx context.Context, refCode string) *int64 {
	var id int64
	if err := r.db.QueryRowContext(ctx, `SELECT id FROM listing_sites WHERE ref_code=$1`, refCode).Scan(&id); err != nil {
		return nil
	}
	return &id
}

// CreateSubmission 创建提交记录
func (r *ListingRepository) CreateSubmission(ctx context.Context, s *model.ListingSubmission) error {
	err := r.db.QueryRowContext(ctx,
		`INSERT INTO listing_submissions (site_id, submit_time, submitter, submission_method, screenshot_url, response_text, result)
		 VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id, created_at`,
		s.SiteID, s.SubmitTime, s.Submitter, s.SubmissionMethod, s.ScreenshotURL, s.ResponseText,
		defaultStr(s.Result, "waiting"),
	).Scan(&s.ID, &s.CreatedAt)
	return err
}

// ListSubmissionsBySiteID 查询某站点的提交历史
func (r *ListingRepository) ListSubmissionsBySiteID(ctx context.Context, siteID int64) ([]*model.ListingSubmission, error) {
	rows, err := r.db.QueryContext(ctx,
		`SELECT id, site_id, submit_time, submitter, submission_method, screenshot_url, response_text, result, created_at
		 FROM listing_submissions WHERE site_id=$1 ORDER BY submit_time DESC`, siteID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var subs []*model.ListingSubmission
	for rows.Next() {
		s := &model.ListingSubmission{}
		if err := rows.Scan(&s.ID, &s.SiteID, &s.SubmitTime, &s.Submitter, &s.SubmissionMethod,
			&s.ScreenshotURL, &s.ResponseText, &s.Result, &s.CreatedAt); err != nil {
			return nil, err
		}
		subs = append(subs, s)
	}
	return subs, rows.Err()
}

// CreateReferral 创建访问记录
func (r *ListingRepository) CreateReferral(ctx context.Context, ref *model.ListingReferral) error {
	return r.db.QueryRowContext(ctx,
		`INSERT INTO listing_referrals (site_id, ref_code, utm_source, utm_medium, visitor_ip, landing_url, user_agent, referer, visit_time)
		 VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id`,
		ref.SiteID, ref.RefCode, ref.UtmSource, ref.UtmMedium,
		ref.VisitorIP, ref.LandingURL, ref.UserAgent, ref.Referer, ref.VisitTime,
	).Scan(&ref.ID)
}

// ConvertReferral 注册成功后回填转化信息：按 IP哈希 + ref_code 找最近24小时内的访问记录
func (r *ListingRepository) ConvertReferral(ctx context.Context, ipHash, refCode string, userID int64) {
	now := time.Now()
	_, _ = r.db.ExecContext(ctx,
		`UPDATE listing_referrals
		 SET registered_user_id=$1, registered_at=$2
		 WHERE id = (
		   SELECT id FROM listing_referrals
		   WHERE visitor_ip=$3 AND ref_code=$4
		     AND visit_time > NOW() - INTERVAL '24 hours'
		     AND registered_user_id IS NULL
		   ORDER BY visit_time DESC
		   LIMIT 1
		 )`,
		userID, now, ipHash, refCode,
	)
}

// MigrateReferralsColumns 为已存在的 listing_referrals 表补齐新列（幂等）
func (r *ListingRepository) MigrateReferralsColumns(ctx context.Context) {
	migrations := []string{
		`ALTER TABLE listing_referrals ADD COLUMN IF NOT EXISTS utm_source VARCHAR(100) NOT NULL DEFAULT ''`,
		`ALTER TABLE listing_referrals ADD COLUMN IF NOT EXISTS utm_medium VARCHAR(100) NOT NULL DEFAULT ''`,
		`ALTER TABLE listing_referrals ADD COLUMN IF NOT EXISTS registered_user_id BIGINT`,
		`ALTER TABLE listing_referrals ADD COLUMN IF NOT EXISTS registered_at TIMESTAMPTZ`,
		`CREATE INDEX IF NOT EXISTS idx_listing_referrals_registered_user ON listing_referrals (registered_user_id)`,
	}
	for _, m := range migrations {
		_, _ = r.db.ExecContext(ctx, m)
	}
}

// HasRecentVisit 检查是否存在最近的访问记录（去重用）
func (r *ListingRepository) HasRecentVisit(ctx context.Context, ipHash, refCode string, duration time.Duration) (bool, error) {
	var count int64
	err := r.db.QueryRowContext(ctx,
		`SELECT COUNT(*) FROM listing_referrals WHERE visitor_ip=$1 AND ref_code=$2 AND visit_time > NOW() - $3::interval`,
		ipHash, refCode, duration.String(),
	).Scan(&count)
	return count > 0, err
}

// GetStats 获取统计数据
func (r *ListingRepository) GetStats(ctx context.Context) (map[string]interface{}, error) {
	stats := make(map[string]interface{})

	countByStatus := func(s string) int64 {
		var n int64
		r.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM listing_sites WHERE status=$1`, s).Scan(&n)
		return n
	}

	var totalSites int64
	r.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM listing_sites`).Scan(&totalSites)
	stats["total_sites"] = totalSites
	stats["pending_sites"] = countByStatus("pending")
	stats["submitted_sites"] = countByStatus("submitted")
	stats["approved_sites"] = countByStatus("approved")
	stats["rejected_sites"] = countByStatus("rejected")

	var totalReferrals int64
	r.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM listing_referrals`).Scan(&totalReferrals)
	stats["total_referrals"] = totalReferrals

	var uniqueReferrals int64
	r.db.QueryRowContext(ctx, `SELECT COUNT(DISTINCT visitor_ip || '|' || ref_code) FROM listing_referrals`).Scan(&uniqueReferrals)
	stats["unique_referrals"] = uniqueReferrals

	return stats, nil
}

// TopSiteStats 单个站点统计
type TopSiteStats struct {
	SiteID   int64  `json:"site_id"`
	SiteName string `json:"site_name"`
	RefCode  string `json:"ref_code"`
	Visits   int64  `json:"visits"`
}

// GetTopSites 获取访问量TOP站点
func (r *ListingRepository) GetTopSites(ctx context.Context, limit int) ([]TopSiteStats, error) {
	rows, err := r.db.QueryContext(ctx, `
		SELECT ls.id, ls.name, ls.ref_code, COUNT(lr.id) AS visits
		FROM listing_sites ls
		LEFT JOIN listing_referrals lr ON ls.id = lr.site_id
		GROUP BY ls.id, ls.name, ls.ref_code
		ORDER BY visits DESC
		LIMIT $1`, limit)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var results []TopSiteStats
	for rows.Next() {
		var s TopSiteStats
		if err := rows.Scan(&s.SiteID, &s.SiteName, &s.RefCode, &s.Visits); err != nil {
			return nil, err
		}
		results = append(results, s)
	}
	return results, rows.Err()
}

// ListReferralsBySiteID 查询某站点的访问记录
func (r *ListingRepository) ListReferralsBySiteID(ctx context.Context, siteID int64, page, pageSize int) ([]*model.ListingReferral, int64, error) {
	var total int64
	if err := r.db.QueryRowContext(ctx, `SELECT COUNT(*) FROM listing_referrals WHERE site_id=$1`, siteID).Scan(&total); err != nil {
		return nil, 0, err
	}

	rows, err := r.db.QueryContext(ctx,
		`SELECT id, site_id, ref_code, visitor_ip, landing_url, user_agent, referer, visit_time
		 FROM listing_referrals WHERE site_id=$1 ORDER BY visit_time DESC LIMIT $2 OFFSET $3`,
		siteID, pageSize, (page-1)*pageSize)
	if err != nil {
		return nil, 0, err
	}
	defer rows.Close()

	var refs []*model.ListingReferral
	for rows.Next() {
		ref := &model.ListingReferral{}
		var siteID sql.NullInt64
		if err := rows.Scan(&ref.ID, &siteID, &ref.RefCode, &ref.VisitorIP,
			&ref.LandingURL, &ref.UserAgent, &ref.Referer, &ref.VisitTime); err != nil {
			return nil, 0, err
		}
		if siteID.Valid {
			v := siteID.Int64
			ref.SiteID = &v
		}
		refs = append(refs, ref)
	}
	return refs, total, rows.Err()
}

// DailyReferralStats 每日访问统计
type DailyReferralStats struct {
	Date   string `json:"date"`
	Visits int64  `json:"visits"`
}

// GetDailyTrend 获取最近N天的访问趋势
func (r *ListingRepository) GetDailyTrend(ctx context.Context, days int) ([]DailyReferralStats, error) {
	rows, err := r.db.QueryContext(ctx, `
		SELECT TO_CHAR(visit_time, 'YYYY-MM-DD') AS date, COUNT(*) AS visits
		FROM listing_referrals
		WHERE visit_time >= NOW() - $1::interval
		GROUP BY 1
		ORDER BY 1`, fmt.Sprintf("%dd", days))
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var results []DailyReferralStats
	for rows.Next() {
		var s DailyReferralStats
		if err := rows.Scan(&s.Date, &s.Visits); err != nil {
			return nil, err
		}
		results = append(results, s)
	}
	return results, rows.Err()
}

func scanSite(row rowScanner) (*model.ListingSite, error) {
	s := &model.ListingSite{}
	if err := row.Scan(&s.ID, &s.Name, &s.URL, &s.SubmitURL, &s.Category, &s.Status,
		&s.RefCode, &s.Priority, &s.SubmissionDate, &s.ApprovalDate, &s.Notes,
		&s.CreatedAt, &s.UpdatedAt); err != nil {
		return nil, err
	}
	return s, nil
}
