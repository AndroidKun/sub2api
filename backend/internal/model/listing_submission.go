// Package model 定义服务层使用的数据模型。
package model

import (
	"time"
)

// ListingSubmission 收录提交历史记录
type ListingSubmission struct {
	ID               int64     `json:"id" gorm:"primaryKey"`
	SiteID           int64     `json:"site_id" gorm:"not null;index"`                   // 关联 listing_sites.id
	SubmitTime       time.Time `json:"submit_time" gorm:"not null"`                     // 提交时间
	Submitter        string    `json:"submitter" gorm:"size:100"`                       // 提交人
	SubmissionMethod string    `json:"submission_method" gorm:"size:50"`                // 提交方式
	ScreenshotURL    string    `json:"screenshot_url" gorm:"size:500"`                  // 截图URL
	ResponseText     string    `json:"response_text" gorm:"type:text"`                  // 对方回复
	Result           string    `json:"result" gorm:"size:20;default:waiting;index"`     // waiting/approved/rejected
	CreatedAt        time.Time `json:"created_at" gorm:"default:CURRENT_TIMESTAMP"`
}

// TableName 指定表名
func (ListingSubmission) TableName() string {
	return "listing_submissions"
}
