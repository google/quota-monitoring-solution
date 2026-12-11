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

import static org.junit.Assert.assertTrue;

import functions.eventpojos.Alert;
import java.util.Arrays;
import java.util.Collections;
import org.junit.Test;

public class AlertMessageTest {
  private Alert alert(Float current, Float max) {
    Alert alert = new Alert();
    alert.setProjectId("project-a");
    alert.setRegion("global");
    alert.setQuotaMetric("example");
    alert.setCurrentConsumption(current);
    alert.setMaxConsumption(max);
    return alert;
  }

  @Test
  public void includesPeakConsumptionWhenCurrentIsBelowThreshold() {
    String message = SendNotification.buildAlertMessage(
        Collections.singletonList(alert(20f, 95f)), null);
    assertTrue(message.contains("Current consumption (%) | Max consumption (%)"));
    assertTrue(message.contains("|project-a|global|`example`|20.0|95.0|"));
  }

  @Test
  public void preservesAppAlertPrefixAndAlignsColumns() {
    String message = SendNotification.buildAlertMessage(
        Collections.singletonList(alert(20f, 95f)), "billing");
    assertTrue(message.contains("|AppCode-billing | ProjectId | Scope |"));
    assertTrue(message.contains("|billing|project-a|global|`example`|20.0|95.0|"));
  }

  @Test
  public void missingMetricDoesNotDiscardOtherAlerts() {
    Alert missing = alert(null, 95f);
    missing.setQuotaMetric(null);
    String message = SendNotification.buildAlertMessage(
        Arrays.asList(missing, alert(20f, 95f)), null);
    assertTrue(message.contains("|project-a|global|N/A|N/A|95.0|"));
    assertTrue(message.contains("|project-a|global|`example`|20.0|95.0|"));
  }

  @Test
  public void displaysMissingConsumptionWithoutMisrepresentingItAsZero() {
    String message = SendNotification.buildAlertMessage(
        Collections.singletonList(alert(null, 95f)), null);
    assertTrue(message.contains("|N/A|95.0|"));
    message = SendNotification.buildAlertMessage(
        Collections.singletonList(alert(95f, null)), null);
    assertTrue(message.contains("|95.0|N/A|"));
  }
}
