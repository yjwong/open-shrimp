package place.wong.shrimp.companion.data

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import java.io.ByteArrayOutputStream

/**
 * Turns a WhatsApp image file into what one image read may carry: a JPEG no
 * longer than [MAX_EDGE] on its long side and no larger than [MAX_JPEG_BYTES].
 *
 * The edge is the size a model reads an image at; anything larger is
 * downscaled again on the far side, so sending it costs upload and nothing
 * else. The byte ceiling is what lets the host fit four images in one 4 MB
 * answer after base64 adds a third.
 */
object ImageDownscale {
    const val MAX_EDGE = 1568
    const val MAX_JPEG_BYTES = 512 * 1024

    /** Files past this get no preview, only the file: no real photo is near it. */
    const val MAX_SOURCE_BYTES = 32L * 1024 * 1024

    private val QUALITIES = intArrayOf(85, 70, 55, 40)

    /**
     * The largest power-of-two subsample that keeps the long edge at or above
     * *maxEdge*, so decoding never throws away detail the final scale needs.
     */
    fun sampleSize(width: Int, height: Int, maxEdge: Int = MAX_EDGE): Int {
        val longEdge = maxOf(width, height)
        var sample = 1
        while (longEdge / (sample * 2) >= maxEdge) sample *= 2
        return sample
    }

    /** *width* x *height* scaled to fit *maxEdge*, aspect kept; never enlarged. */
    fun fitted(width: Int, height: Int, maxEdge: Int = MAX_EDGE): Pair<Int, Int> {
        val longEdge = maxOf(width, height)
        if (longEdge <= maxEdge) return width to height
        val scale = maxEdge.toDouble() / longEdge
        return maxOf(1, Math.round(width * scale).toInt()) to maxOf(1, Math.round(height * scale).toInt())
    }

    /**
     * The JPEG for *source*, or null if it does not decode as an image or
     * cannot be brought under [MAX_JPEG_BYTES] at the lowest quality tried.
     */
    fun jpeg(source: ByteArray): ByteArray? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(source, 0, source.size, bounds)
        if (bounds.outWidth <= 0 || bounds.outHeight <= 0) return null
        val options = BitmapFactory.Options().apply {
            inSampleSize = sampleSize(bounds.outWidth, bounds.outHeight)
        }
        val decoded = BitmapFactory.decodeByteArray(source, 0, source.size, options) ?: return null
        val (width, height) = fitted(decoded.width, decoded.height)
        val scaled = if (width == decoded.width && height == decoded.height) {
            decoded
        } else {
            Bitmap.createScaledBitmap(decoded, width, height, true).also { decoded.recycle() }
        }
        try {
            for (quality in QUALITIES) {
                val out = ByteArrayOutputStream()
                scaled.compress(Bitmap.CompressFormat.JPEG, quality, out)
                if (out.size() <= MAX_JPEG_BYTES) return out.toByteArray()
            }
            return null
        } finally {
            scaled.recycle()
        }
    }
}
