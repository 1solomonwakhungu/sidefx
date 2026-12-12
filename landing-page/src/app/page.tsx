import { SidefxLanding } from "@/components/sidefx-landing";
import {
  ComparisonSection,
  HarloEcosystemStrip,
  JsonLdSchemas,
  SpecsPricingSection,
} from "@/components/reference-sections";

export default function HomePage() {
  return (
    <>
      <JsonLdSchemas page="home" />
      <SidefxLanding
        specsSection={<SpecsPricingSection />}
        compareSection={<ComparisonSection showComparePageLink />}
        ecosystemSection={<HarloEcosystemStrip />}
      />
    </>
  );
}
