package place.wong.shrimp.companion.data

import org.junit.Assert.assertEquals
import org.junit.Test

class ImageDownscaleTest {
    @Test
    fun `a small image is decoded whole and never enlarged`() {
        assertEquals(1, ImageDownscale.sampleSize(1200, 900))
        assertEquals(1200 to 900, ImageDownscale.fitted(1200, 900))
    }

    @Test
    fun `subsampling stops before the long edge drops under the target`() {
        // 4000 / 2 = 2000 is still above 1568; 4000 / 4 = 1000 is not.
        assertEquals(2, ImageDownscale.sampleSize(4000, 3000))
        assertEquals(4, ImageDownscale.sampleSize(8000, 6000))
    }

    @Test
    fun `the fitted size keeps the aspect with the long edge at the limit`() {
        assertEquals(1568 to 1176, ImageDownscale.fitted(4000, 3000))
        assertEquals(882 to 1568, ImageDownscale.fitted(1080, 1920))
    }
}
