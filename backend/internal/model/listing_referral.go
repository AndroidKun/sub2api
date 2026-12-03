// Package model 定义服务层使用的数据模型。
package model

import (
	"time"
)

// ListingReferral 收录站来源访问记录
type ListingReferral struct {
	ID         int64     `json:"id" gorm:"primaryKey"`
	SiteID     *int64    `json:"site_id" gorm:"index"`                          // 关联 listing_sites.id，可为NULL
	RefCode    string    `json:"ref_code" gorm:"size:50;not null;index"`        // URL中的ref参数值
	VisitorIP  string    `json:"visitor_ip" gorm:"size:64"`                     // IP哈希（隐私友好）
	LandingURL string    `json:"landing_url" gorm:"size:1000"`                  // 落地页URL
	UserAgent  string    `json:"user_agent" gorm:"size:500"`                    // User-Agent
	Referer    string    `json:"referer" gorm:"size:1000"`                      // HTTP Referer
	VisitTime  time.Time `json:"visit_time" gorm:"not null;index"`              // 访问时间
}

// TableName 指定表名
func (ListingReferral) TableName() string {
	return "listing_referrals"
}
