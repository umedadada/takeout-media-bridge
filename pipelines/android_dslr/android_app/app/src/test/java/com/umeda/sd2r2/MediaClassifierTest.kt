package com.umeda.sd2r2

import com.umeda.sd2r2.domain.MediaClassifier
import com.umeda.sd2r2.domain.MediaType
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import java.util.TimeZone

class MediaClassifierTest {

    @Test
    fun classifyRecognizesRawJpegAndVideos() {
        assertEquals(MediaType.IMAGE, MediaClassifier.classify("DSC01234.ARW"))
        assertEquals(MediaType.IMAGE, MediaClassifier.classify("IMG_9999.CR3"))
        assertEquals(MediaType.IMAGE, MediaClassifier.classify("DSC_0001.NEF"))
        assertEquals(MediaType.IMAGE, MediaClassifier.classify("DSCF0001.RAF"))
        assertEquals(MediaType.IMAGE, MediaClassifier.classify("photo.jpg"))
        assertEquals(MediaType.VIDEO, MediaClassifier.classify("C0012.MP4"))
        assertEquals(MediaType.VIDEO, MediaClassifier.classify("MVI_0001.MOV"))
        assertNull(MediaClassifier.classify("C0012M01.XML"))
        assertNull(MediaClassifier.classify("._DSC01234.JPG"))
        assertNull(MediaClassifier.classify("readme.txt"))
    }

    @Test
    fun buildR2KeyMatchesRouterConvention() {
        // 2026-12-06T00:00:00Z
        val epoch = 1796515200000L
        val keyImg = MediaClassifier.buildR2Key("DSC01234.ARW", MediaType.IMAGE, epoch, TimeZone.getTimeZone("UTC"))
        val keyVid = MediaClassifier.buildR2Key("C0012.MP4", MediaType.VIDEO, epoch, TimeZone.getTimeZone("UTC"))
        assertEquals("android-dslr/inbox/2026-12-06/image/DSC01234.ARW", keyImg)
        assertEquals("android-dslr/inbox/2026-12-06/video/C0012.MP4", keyVid)
    }
}
