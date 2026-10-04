package com.example.help_stu_agent.ui.meetingMem

import com.google.gson.Gson
import com.google.gson.JsonParser
import org.junit.Assert.assertEquals
import org.junit.Test

class MeetingMinutesParserTest {
    @Test fun existingMarkdownGrammarMatchesServerGoldenCases() {
        val resource = requireNotNull(javaClass.getResourceAsStream("/meeting_minutes_golden.json"))
        val cases = resource.bufferedReader(Charsets.UTF_8).use { JsonParser().parse(it).asJsonArray }
        cases.forEach { value ->
            val case = value.asJsonObject
            val expected = Gson().fromJson(case.get("expected"), MeetingMinutes::class.java)
            assertEquals(expected, parseMeetingMinutesMarkdown(case.get("raw").asString))
        }
    }
}
