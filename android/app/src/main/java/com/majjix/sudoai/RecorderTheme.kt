package com.majjix.sudoai

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.FormatStyle

private val amber = Color(0xFFFFAE64)
internal val lcd = Color(0xFFE9E8BA)
internal val lcdInk = Color(0xFF282C1D)

internal fun recorderColors() =
    darkColorScheme(
        primary = amber,
        onPrimary = Color(0xFF291A0D),
        primaryContainer = Color(0xFF4A3525),
        onPrimaryContainer = Color(0xFFFFDDBF),
        secondary = Color(0xFFD1D1AA),
        secondaryContainer = Color(0xFF404235),
        onSecondaryContainer = Color(0xFFE9E8BA),
        background = Color(0xFF191A19),
        surface = Color(0xFF252624),
        surfaceVariant = Color(0xFF363731),
        onSurfaceVariant = Color(0xFFC8C8BD),
        onBackground = Color(0xFFFCF8ED),
        onSurface = Color(0xFFFCF8ED),
        outline = Color(0xFF83847A),
    )

@Composable
internal fun RecorderDisplay(state: String, title: String?, elapsed: String) {
    Surface(color = lcd, contentColor = lcdInk, shape = RoundedCornerShape(5.dp)) {
        Column(
            Modifier.fillMaxWidth().padding(16.dp),
            verticalArrangement = Arrangement.spacedBy(4.dp),
        ) {
            Text(
                state,
                Modifier.semantics { heading() },
                style = MaterialTheme.typography.titleMedium,
            )
            Text(
                elapsed,
                fontFamily = FontFamily.Monospace,
                style = MaterialTheme.typography.displaySmall,
            )
            if (!title.isNullOrBlank()) Text(title, style = MaterialTheme.typography.bodyMedium)
        }
    }
}

@Composable
internal fun AudioSourceRow(label: String, status: String, bars: Int?) {
    Column(
        Modifier.fillMaxWidth().padding(vertical = 5.dp),
        verticalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        Text(label, fontWeight = FontWeight.SemiBold)
        Text(
            status,
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        if (bars != null) {
            Row(horizontalArrangement = Arrangement.spacedBy(3.dp)) {
                repeat(12) { i ->
                    Spacer(
                        Modifier.width(12.dp)
                            .height(5.dp)
                            .background(if (i < bars) amber else Color(0xFF505149))
                    )
                }
            }
        }
        HorizontalDivider(Modifier.padding(top = 6.dp))
    }
}

@Composable
internal fun PageTitle(text: String) {
    Text(
        text,
        Modifier.semantics { heading() },
        style = MaterialTheme.typography.headlineLarge,
        fontWeight = FontWeight.SemiBold,
    )
}

@Composable
internal fun StateLabel(text: String) {
    Surface(color = MaterialTheme.colorScheme.surfaceVariant, shape = RoundedCornerShape(8.dp)) {
        Text(
            text,
            Modifier.padding(horizontal = 12.dp, vertical = 6.dp),
            style = MaterialTheme.typography.bodyMedium,
        )
    }
}

internal fun formatDate(raw: String): String =
    runCatching {
            DateTimeFormatter.ofLocalizedDateTime(FormatStyle.MEDIUM, FormatStyle.SHORT)
                .withZone(ZoneId.systemDefault())
                .format(Instant.parse(raw))
        }
        .getOrDefault(raw)

@Composable
internal fun RecordMark() {
    Canvas(Modifier.size(30.dp)) {
        listOf(.33f, .64f, .43f).forEachIndexed { i, height ->
            val x = size.width * (.2f + i * .3f)
            drawLine(
                amber,
                Offset(x, size.height * .16f),
                Offset(x, size.height * .84f),
                2.dp.toPx(),
            )
            drawLine(
                amber,
                Offset(x - 3.dp.toPx(), size.height * height),
                Offset(x + 3.dp.toPx(), size.height * height),
                4.dp.toPx(),
            )
        }
    }
}
