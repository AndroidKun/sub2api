package routes

import (
	"github.com/Wei-Shaw/sub2api/internal/handler"
	"github.com/gin-gonic/gin"
)

// RegisterListingPublicRoutes registers the public referral tracking endpoint
func RegisterListingPublicRoutes(r *gin.Engine, h *handler.Handlers) {
	// Public tracking endpoint - no authentication required
	r.POST("/api/track/referral", h.Admin.Listing.TrackVisit)
}
