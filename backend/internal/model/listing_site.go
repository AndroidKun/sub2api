// Package model 定义服务层使用的数据模型。
package model

import (
	"time"
)

// ListingSite AI导航收录站点
type ListingSite struct {
	ID             int64      `json:"id" gorm:"primaryKey"`
	Name           string     `json:"name" gorm:"size:100;not null"`                       // 站点名称
	URL            string     `json:"url" gorm:"size:500;not null"`                        // 站点URL
	SubmitURL      string     `json:"submit_url" gorm:"size:500"`                          // 提交入口URL
	Category       string     `json:"category" gorm:"size:50;default:unknown"`             // free/paid/unknown
	Status         string     `json:"status" gorm:"size:20;default:pending;index"`         // pending/submitted/approved/rejected
	RefCode        string     `json:"ref_code" gorm:"size:50;uniqueIndex"`                 // URL追踪标识
	Priority       int        `json:"priority" gorm:"default:0"`                           // 优先级
	SubmissionDate *time.Time `json:"submission_date"`                                     // 提交时间
	ApprovalDate   *time.Time `json:"approval_date"`                                       // 通过时间
	Notes          string     `json:"notes" gorm:"type:text"`                              // 备注
	CreatedAt      time.Time  `json:"created_at" gorm:"default:CURRENT_TIMESTAMP"`
	UpdatedAt      time.Time  `json:"updated_at" gorm:"default:CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"`
}

// TableName 指定表名
func (ListingSite) TableName() string {
	return "listing_sites"
}

// Validate 验证配置有效性
func (s *ListingSite) Validate() error {
	if s.Name == "" {
		return &ValidationError{Field: "name", Message: "name is required"}
	}
	if s.URL == "" {
		return &ValidationError{Field: "url", Message: "url is required"}
	}
	if s.Category != "" && s.Category != "free" && s.Category != "paid" && s.Category != "unknown" {
		return &ValidationError{Field: "category", Message: "invalid category"}
	}
	if s.Status != "" && s.Status != "pending" && s.Status != "submitted" && s.Status != "approved" && s.Status != "rejected" {
		return &ValidationError{Field: "status", Message: "invalid status"}
	}
	return nil
}
