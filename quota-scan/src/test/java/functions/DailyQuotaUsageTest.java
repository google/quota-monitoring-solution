/*
Copyright 2023 Google LLC
   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at
       http://www.apache.org/licenses/LICENSE-2.0
   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
*/

package functions;

import static org.junit.Assert.assertEquals;

import com.google.monitoring.v3.TimeInterval;
import com.google.monitoring.v3.TimeSeriesData.PointData;
import com.google.monitoring.v3.TypedValue;
import com.google.protobuf.Timestamp;
import java.util.Arrays;
import java.util.Collections;
import java.util.Map;
import org.junit.Test;

public class DailyQuotaUsageTest {
  private static PointData point(long seconds, long usage) {
    return PointData.newBuilder()
        .setTimeInterval(TimeInterval.newBuilder()
            .setEndTime(Timestamp.newBuilder().setSeconds(seconds)))
        .addValues(TypedValue.newBuilder().setInt64Value(usage))
        .build();
  }

  @Test
  public void lowerUsageQuotaDoesNotInheritPreviousPeak() {
    Map<String, Long> first = ScanProjectQuotasHelper.aggregateDailyUsage(
        Arrays.asList(point(100, 900), point(200, 500)), 200);
    Map<String, Long> second = ScanProjectQuotasHelper.aggregateDailyUsage(
        Arrays.asList(point(100, 10), point(200, 20)), 200);
    assertEquals(Long.valueOf(900), first.get("max"));
    assertEquals(Long.valueOf(500), first.get("current"));
    assertEquals(Long.valueOf(20), second.get("max"));
    assertEquals(Long.valueOf(20), second.get("current"));
  }

  @Test
  public void missingCurrentPointDoesNotInheritOtherQuotaUsage() {
    ScanProjectQuotasHelper.aggregateDailyUsage(
        Collections.singletonList(point(200, 500)), 200);
    Map<String, Long> result = ScanProjectQuotasHelper.aggregateDailyUsage(
        Collections.singletonList(point(100, 10)), 200);
    assertEquals(Long.valueOf(0), result.get("current"));
    assertEquals(Long.valueOf(10), result.get("max"));
  }
}
