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

import functions.eventpojos.ProjectQuota;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import org.junit.Test;

public class QuotaIdentityTest {
  private static ProjectQuota quota(String metric, String method, String limit, String region) {
    ProjectQuota quota = new ProjectQuota();
    quota.setProjectId("project");
    quota.setMetric(metric);
    quota.setApiMethod(method);
    quota.setLimitName(limit);
    quota.setRegion(region);
    quota.setQuotaType("RATE");
    return quota;
  }

  @Test
  public void preservesDifferentMetricsAndMethodsSharingLimitAndRegion() {
    Map<List<String>, ProjectQuota> quotas = new HashMap<>();
    for (ProjectQuota quota : new ProjectQuota[] {
        quota("metric-a", "method-a", "limit", "global"),
        quota("metric-b", "method-a", "limit", "global"),
        quota("metric-a", "method-b", "limit", "global")}) {
      quotas.put(ScanProjectQuotasHelper.quotaIdentity(quota), quota);
    }
    assertEquals(3, quotas.size());
  }

  @Test
  public void avoidsConcatenationCollisionAndRetainsExactDeduplication() {
    Map<List<String>, ProjectQuota> quotas = new HashMap<>();
    for (ProjectQuota quota : new ProjectQuota[] {
        quota("metric", "method", "ab", "c"),
        quota("metric", "method", "a", "bc"),
        quota("metric", "method", "ab", "c")}) {
      quotas.put(ScanProjectQuotasHelper.quotaIdentity(quota), quota);
    }
    assertEquals(2, quotas.size());
  }
}
